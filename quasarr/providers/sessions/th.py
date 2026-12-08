# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH login and session handling.

Every request stays on one origin, https on the configured host: the host is
validated before the first request, each request goes straight to the
transport adapter (Requests never resolves a redirect itself), and every
redirect hop is checked before it is followed. The stored session is a small
JSON record of the host's cookies, sealed with AES-GCM under a key derived
from Quasarr's config key, and bound to its generation, the origin and the
credentials; it is never unpickled. The key lives in the same Quasarr.db, so
the seal stops tampering and single-value leaks, not someone who reads the
whole database.

One operation reads the TH settings once and checks them again under the
renewal lock before anything is stored, removed or logged in; stored sessions
are only replaced or removed while they are still the value the caller read.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from contextlib import contextmanager
from urllib.parse import urljoin, urlsplit

import requests
from bs4 import BeautifulSoup
from Cryptodome.Cipher import AES
from filelock import FileLock
from filelock import Timeout as FileLockTimeout
from requests.cookies import extract_cookies_to_jar

from quasarr.constants import SESSION_REQUEST_TIMEOUT_SECONDS
from quasarr.providers.hostname_issues import clear_hostname_issue, mark_hostname_issue
from quasarr.providers.log import debug, info
from quasarr.storage.config import _get_encryption_params

hostname = "th"

LOGIN_PATH = "/accedi"
LOGIN_NEXT = "/"

# Only logged-in visitors get the user menu with these links; never request them
USER_MENU_SELECTOR = "#user-menu-panel"
USER_MENU_LINKS = ('a[href="/esci"]', 'a[href="/account/area"]')

MAX_REDIRECTS = 5
MAX_BODY_BYTES = 8 * 1024 * 1024
_CHUNK_BYTES = 16 * 1024

# stored value: "th2:<generation>:<base64 nonce + tag + sealed JSON record>"
_RECORD_PREFIX = "th2"
_RECORD_VERSION = 2
_NONCE_BYTES = 12
_TAG_BYTES = 16
_MAX_COOKIES = 50
_MAX_COOKIE_CHARS = 4096
_MAX_RECORD_CHARS = 512 * 1024
_COOKIE_NAME = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,256}$")
_GENERATION = re.compile(r"^[0-9a-f]{32}$")
_HOST = re.compile(
    r"^(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+"
    r"(?:[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?|xn--[a-z0-9-]{1,59})$"
)
_HTML_TYPES = ("", "text/html", "application/xhtml+xml")

_thread_lock = threading.Lock()
_account_cache = {}


class SkippedSiteError(Exception):
    """Raised when TH is not configured, its login was skipped or failed."""


class SettingsChangedError(SkippedSiteError):
    """Raised when hostname, credentials or skip_login changed mid-operation."""


class SessionExpiredError(Exception):
    """Raised when TH still answers with its login page after a fresh login."""


class OriginError(Exception):
    """Raised when a request or one of its redirects would leave the TH origin."""


class DeadlineError(Exception):
    """Raised when the caller's deadline passes before TH answered."""


class ResponseTooLargeError(requests.exceptions.RequestException):
    """Raised when a TH response body exceeds MAX_BODY_BYTES."""


# --- origin -------------------------------------------------------------------


def canonical_host(value):
    """The configured host as a plain lower-case DNS name, or None if it is not one."""
    host = (value or "").strip().lower().rstrip(".")
    return host if _HOST.match(host) else None


def _origin(host):
    return f"https://{host}"


def _check_url(url, host):
    """Raise OriginError unless ``url`` is an https URL on exactly ``host``."""
    try:
        parts = urlsplit(url)
        port = parts.port
    except (ValueError, TypeError) as e:
        raise OriginError("Malformed URL") from e
    if (
        parts.scheme != "https"
        or parts.hostname != host
        or port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        raise OriginError("URL outside the TH origin")
    return url


# --- deadline -----------------------------------------------------------------


def _remaining(deadline):
    """Seconds left before ``deadline`` (a time.monotonic() value), or None."""
    if deadline is None:
        return None
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DeadlineError("Deadline passed")
    return remaining


def _timeout(deadline, cap=SESSION_REQUEST_TIMEOUT_SECONDS):
    remaining = _remaining(deadline)
    return cap if remaining is None else min(cap, remaining)


# --- transport ----------------------------------------------------------------


def _read_body(response, deadline, abandoned=None):
    """Read the decoded body within the deadline and the size cap."""
    chunks = []
    size = 0
    try:
        for chunk in response.iter_content(_CHUNK_BYTES):
            if abandoned is not None and abandoned.is_set():
                return
            _remaining(deadline)
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                raise ResponseTooLargeError("TH response too large")
            chunks.append(chunk)
    finally:
        response.close()
    response._content = b"".join(chunks)
    response._content_consumed = True


def _abort(response):
    """Wake a read blocked on this response's socket.

    The reading worker closes the response itself: closing it here would wait
    for the buffer lock that worker holds. Shutting down a duplicate of the
    socket's descriptor ends the connection, so the blocked read returns.
    """
    try:
        fd = response.raw._fp.fp.fileno()
        duplicate = socket.socket(fileno=os.dup(fd))
    except Exception:
        return
    try:
        duplicate.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    finally:
        duplicate.close()


def _send(sess, prepared, deadline, cap):
    """Send one prepared request through the adapter and read its body.

    Session.send is not used: even without redirects it parses Location and
    may read a redirect body before TH could check them. With a deadline the
    exchange runs in a worker thread; at the deadline the caller gets
    DeadlineError and the worker's socket is shut down once the response
    exists. Before the headers arrive the worker can only stop at its own
    connect/read timeout, which never exceeds the time left when it started.
    """
    timeout = _timeout(deadline, cap)
    env = sess.merge_environment_settings(prepared.url, {}, True, None, None)
    adapter = sess.get_adapter(prepared.url)

    def exchange(box, abandoned):
        try:
            box["response"] = adapter.send(
                prepared,
                stream=True,
                timeout=(timeout, timeout),
                verify=env["verify"],
                cert=env["cert"],
                proxies=env["proxies"],
            )
            _read_body(box["response"], deadline, abandoned)
        except BaseException as e:  # handed to the caller below
            box["error"] = e

    box = {}
    if deadline is None:
        exchange(box, None)
    else:
        abandoned = threading.Event()
        worker = threading.Thread(target=exchange, args=(box, abandoned), daemon=True)
        worker.start()
        worker.join(max(0.0, deadline - time.monotonic()))
        if worker.is_alive():
            abandoned.set()
            if "response" in box:
                _abort(box["response"])
            raise DeadlineError("Deadline passed")
    error = box.get("error")
    if error is not None:
        if (
            isinstance(error, (requests.Timeout, requests.ConnectionError))
            and deadline is not None
            and time.monotonic() >= deadline - 0.05
        ):
            # a transport timeout at the deadline is the deadline, not the site
            raise DeadlineError("Deadline passed") from error
        raise error
    response = box["response"]
    extract_cookies_to_jar(sess.cookies, prepared, response.raw)
    return response


def _request(
    sess,
    host,
    method,
    url,
    deadline,
    *,
    data=None,
    params=None,
    follow=True,
    cap=SESSION_REQUEST_TIMEOUT_SECONDS,
):
    """One TH request with every redirect hop checked against the origin."""
    history = []
    for _ in range(MAX_REDIRECTS + 1):
        _check_url(url, host)
        prepared = sess.prepare_request(
            requests.Request(method, url, data=data, params=params)
        )
        _check_url(prepared.url, host)
        response = _send(sess, prepared, deadline, cap)
        location = response.headers.get("Location")
        if not (follow and response.is_redirect and location):
            response.history = history
            return response
        try:
            target = urljoin(prepared.url, location)
        except ValueError as e:
            raise OriginError("Malformed redirect") from e
        _check_url(target, host)
        if response.status_code in (307, 308) and method.upper() != "GET":
            # never resend a body, even on the same origin
            response.history = history
            return response
        history.append(response)
        method, url, data, params = "GET", target, None, None
    raise requests.TooManyRedirects("Too many TH redirects")


def _sanitized(error):
    """The same kind of error, without the URL or host its text may carry."""
    if isinstance(error, requests.RequestException):
        try:
            return type(error)(
                type(error).__name__, response=getattr(error, "response", None)
            )
        except Exception:
            return requests.RequestException(type(error).__name__)
    return error


def _http_error(response):
    return requests.HTTPError(f"HTTP {response.status_code}", response=response)


# --- login detection ----------------------------------------------------------


def _points_to_login(url, host):
    try:
        parsed = urlsplit(urljoin(f"{_origin(host)}/", url or ""))
        return parsed.hostname == host and parsed.path.rstrip("/") == LOGIN_PATH
    except (ValueError, TypeError):
        return False


def _has_login_form(html, host):
    """Whether the page offers TH's own login form (posted to its /accedi)."""
    if not html:
        return False
    soup = BeautifulSoup(html, "html.parser")
    for form in soup.find_all("form"):
        if _points_to_login(form.get("action") or "", host) and form.find(
            "input", attrs={"name": "password"}
        ):
            return True
    return False


def _has_user_menu(html):
    """Whether the page shows the logged-in user menu with its account links."""
    if not html:
        return False
    panel = BeautifulSoup(html, "html.parser").select_one(USER_MENU_SELECTOR)
    return bool(panel) and any(panel.select_one(link) for link in USER_MENU_LINKS)


def is_session_expired(response, host):
    """Whether a TH response shows the login page instead of the requested one."""
    for r in [*response.history, response]:
        if 300 <= r.status_code < 400 and _points_to_login(
            r.headers.get("Location"), host
        ):
            return True
    if _points_to_login(response.url, host):
        return True
    content_type = (
        response.headers.get("Content-Type", "").split(";")[0].strip().lower()
    )
    return content_type in _HTML_TYPES and _has_login_form(response.text, host)


# --- stored record ------------------------------------------------------------


def _db(shared_state):
    return shared_state.values["database"]("sessions")


def _session_key():
    """TH's own key, derived from Quasarr's config key (same Quasarr.db)."""
    config_key, _ = _get_encryption_params()
    return hmac.new(config_key, b"quasarr th session record v2", "sha256").digest()


def _account(host, user, password):
    """Costly keyed digest of origin and credentials, never stored in clear."""
    key = _session_key()
    material = "\0".join((_origin(host), user or "", password or "")).encode()
    cache_key = hashlib.sha256(key + b"\0" + material).hexdigest()
    cached = _account_cache.get(cache_key)
    if cached is None:
        salt = hmac.new(key, b"account", "sha256").digest()
        cached = hashlib.scrypt(material, salt=salt, n=2**14, r=8, p=1, dklen=32).hex()
        _account_cache.clear()
        _account_cache[cache_key] = cached
    return cached


def _aad(generation, host):
    return f"{_RECORD_PREFIX}:{generation}:{_origin(host)}".encode()


def _host_cookies(sess, host):
    cookies = []
    for cookie in sess.cookies:
        if cookie.domain.lstrip(".") != host:
            continue
        cookies.append(
            {
                "name": cookie.name,
                "value": cookie.value,
                "path": cookie.path or "/",
                "expires": cookie.expires,
            }
        )
    return sorted(cookies, key=lambda c: (c["name"], c["path"]))


def _encode(host, account, cookies, generation):
    record = {
        "v": _RECORD_VERSION,
        "origin": _origin(host),
        "account": account,
        "cookies": cookies,
    }
    nonce = secrets.token_bytes(_NONCE_BYTES)
    cipher = AES.new(_session_key(), AES.MODE_GCM, nonce=nonce)
    cipher.update(_aad(generation, host))
    sealed, tag = cipher.encrypt_and_digest(json.dumps(record).encode("utf-8"))
    blob = base64.b64encode(nonce + tag + sealed).decode()
    return f"{_RECORD_PREFIX}:{generation}:{blob}"


def _generation_of(raw):
    """Generation of a stored value, or None for a legacy or malformed one."""
    parts = raw.split(":", 2) if isinstance(raw, str) else []
    if len(parts) == 3 and parts[0] == _RECORD_PREFIX and _GENERATION.match(parts[1]):
        return parts[1]
    return None


def _valid_cookie(cookie):
    if not isinstance(cookie, dict) or set(cookie) != {
        "name",
        "value",
        "path",
        "expires",
    }:
        return False
    expires = cookie["expires"]
    return (
        isinstance(cookie["name"], str)
        and bool(_COOKIE_NAME.match(cookie["name"]))
        and isinstance(cookie["value"], str)
        and len(cookie["value"]) <= _MAX_COOKIE_CHARS
        and isinstance(cookie["path"], str)
        and cookie["path"].startswith("/")
        and len(cookie["path"]) <= 1024
        and (
            expires is None or (type(expires) is int and expires >= 0)  # noqa: E721 - no bools
        )
    )


def _decode(raw, host, account):
    """Generation and cookies of a value sealed for this origin and account, or None."""
    generation = _generation_of(raw)
    if generation is None or len(raw) > _MAX_RECORD_CHARS:
        return None
    try:
        blob = base64.b64decode(raw.split(":", 2)[2], validate=True)
        nonce = blob[:_NONCE_BYTES]
        tag = blob[_NONCE_BYTES : _NONCE_BYTES + _TAG_BYTES]
        cipher = AES.new(_session_key(), AES.MODE_GCM, nonce=nonce)
        cipher.update(_aad(generation, host))
        plain = cipher.decrypt_and_verify(blob[_NONCE_BYTES + _TAG_BYTES :], tag)
        record = json.loads(plain.decode("utf-8"))
    except Exception:
        return None
    if (
        not isinstance(record, dict)
        or set(record) != {"v", "origin", "account", "cookies"}
        or record["v"] != _RECORD_VERSION
        or record["origin"] != _origin(host)
        or not isinstance(record["account"], str)
        or not hmac.compare_digest(record["account"], account)
        or not isinstance(record["cookies"], list)
        or not 0 < len(record["cookies"]) <= _MAX_COOKIES
        or not all(_valid_cookie(c) for c in record["cookies"])
    ):
        return None
    return generation, record["cookies"]


def _new_session(shared_state):
    sess = requests.Session()
    sess.headers.update({"User-Agent": shared_state.values["user_agent"]})
    return sess


def _restore(shared_state, host, generation, cookies):
    sess = _new_session(shared_state)
    for c in cookies:
        # the cookie matches the host and its subdomains; isolation comes from
        # _check_url, which never lets a request leave the exact host
        sess.cookies.set(
            c["name"],
            c["value"],
            domain=host,
            path=c["path"],
            expires=c["expires"],
            secure=True,
            rest={"HttpOnly": None},
        )
    sess.cookies.clear_expired_cookies()
    if not _host_cookies(sess, host):
        return None
    sess.th_generation = generation
    sess.th_cookies = _host_cookies(sess, host)
    return sess


def _store(shared_state, sess, host, account):
    """Store the session as a new generation; the caller holds the renewal lock."""
    generation = secrets.token_hex(16)
    cookies = _host_cookies(sess, host)
    _db(shared_state).update_store(
        hostname, _encode(host, account, cookies, generation)
    )
    sess.th_generation = generation
    sess.th_cookies = cookies


@contextmanager
def _renewal_lock(shared_state, deadline):
    """Serialize every TH session write, across threads and processes.

    Only TH writes its key in the sessions table, and only under this lock,
    so a read and a write inside it act as one compare-and-set.
    """
    remaining = _remaining(deadline)
    if not _thread_lock.acquire(timeout=-1 if remaining is None else remaining):
        raise DeadlineError("Deadline passed waiting for the TH session")
    try:
        dbfile = shared_state.values.get("dbfile")
        if not dbfile:
            yield
            return
        lock = FileLock(f"{dbfile}.th-session.lock")
        remaining = _remaining(deadline)
        try:
            lock.acquire(timeout=-1 if remaining is None else remaining)
        except FileLockTimeout as e:
            raise DeadlineError("Deadline passed waiting for the TH session") from e
        try:
            yield
        finally:
            lock.release()
    finally:
        _thread_lock.release()


def _drop_if(shared_state, expected):
    """Remove the stored value only while it is still ``expected``.

    ``expected`` is a generation, or the raw value for one that has none.
    The caller holds the renewal lock.
    """
    raw = _db(shared_state).retrieve(hostname)
    if raw is None:
        return
    generation = _generation_of(raw)
    if raw == expected or (generation is not None and generation == expected):
        _db(shared_state).delete(hostname)
        debug("TH session marked as invalid!")


# --- settings -----------------------------------------------------------------


def _settings(shared_state):
    """Host, user and password when TH may log in, else the reason it may not."""
    raw_host = shared_state.values["config"]("Hostnames").get(hostname)
    if not raw_host:
        return None, "Missing hostname"
    host = canonical_host(raw_host)
    if not host:
        return None, "Invalid hostname"
    if shared_state.values["database"]("skip_login").retrieve(hostname):
        return None, "Login skipped"
    section = shared_state.values["config"](hostname.upper())
    user, password = section.get("user"), section.get("password")
    if not user or not password:
        return None, "Missing credentials"
    return (host, user, password), None


def _confirm_settings(shared_state, settings):
    """Raise SettingsChangedError unless the TH settings still equal ``settings``."""
    current, _ = _settings(shared_state)
    if current != settings:
        raise SettingsChangedError(f"Site '{hostname}' settings changed")


# --- login --------------------------------------------------------------------


def _is_start_page(location, host):
    try:
        target = urlsplit(urljoin(f"{_origin(host)}/", location or ""))
        port = target.port
    except (ValueError, TypeError):
        return False
    return (
        bool(location)
        and target.scheme == "https"
        and target.hostname == host
        and port in (None, 443)
        and target.path == LOGIN_NEXT
    )


def _login(shared_state, host, user, password, deadline):
    """Log in and confirm it; the session or None. DeadlineError propagates."""
    sess = _new_session(shared_state)
    origin = _origin(host)
    try:
        login_r = _request(
            sess,
            host,
            "POST",
            f"{origin}{LOGIN_PATH}?next=%2F",
            deadline,
            data={"next": LOGIN_NEXT, "login": user, "password": password},
            follow=False,
        )
    except requests.RequestException as e:
        info(f"TH login request failed ({type(e).__name__})")
        mark_hostname_issue(hostname, "session", _sanitized(e))
        return None

    if login_r.status_code >= 400:
        info(f"TH login answered HTTP {login_r.status_code}")
        mark_hostname_issue(hostname, "session", _http_error(login_r))
        return None

    if login_r.status_code != 302 or not _is_start_page(
        login_r.headers.get("Location"), host
    ):
        info("TH rejected login")
        mark_hostname_issue(hostname, "session", "Login rejected")
        return None

    if not _host_cookies(sess, host):
        info("TH login set no session cookie")
        mark_hostname_issue(hostname, "session", "No session cookie")
        return None

    try:
        verify_r = _request(sess, host, "GET", f"{origin}/", deadline, follow=False)
    except requests.RequestException as e:
        info(f"TH login verification request failed ({type(e).__name__})")
        mark_hostname_issue(hostname, "session", _sanitized(e))
        return None

    if verify_r.status_code >= 400:
        info(f"TH login verification answered HTTP {verify_r.status_code}")
        mark_hostname_issue(hostname, "session", _http_error(verify_r))
        return None

    if (
        not 200 <= verify_r.status_code < 300
        or is_session_expired(verify_r, host)
        or not _host_cookies(sess, host)
        or not _has_user_menu(verify_r.text)
    ):
        info("TH login verification failed - the start page shows no user menu")
        mark_hostname_issue(hostname, "session", "Login verification failed")
        return None

    return sess


def _login_and_store(shared_state, settings, deadline):
    """Log in and store the session; the caller holds the lock and checked settings."""
    host, user, password = settings
    sess = _login(shared_state, host, user, password, deadline)
    if sess is None:
        return None
    # settings may have changed while the login request ran
    _confirm_settings(shared_state, settings)
    _store(shared_state, sess, host, _account(host, user, password))
    clear_hostname_issue(hostname)
    info("TH session successfully created using user/password")
    return sess


def create_and_persist_session(shared_state, deadline=None):
    """Log in through the TH form, confirm the login and store the session.

    A redirect alone does not prove a login: the session cookie must be set and
    the start page must answer 2xx with the logged-in user menu. Settings,
    including skip_login, are read under the renewal lock.
    """
    with _renewal_lock(shared_state, deadline):
        settings, reason = _settings(shared_state)
        if settings is None:
            info(f"TH login not possible: {reason}")
            if reason != "Login skipped":
                mark_hostname_issue(hostname, "session", reason)
            return None
        try:
            return _login_and_store(shared_state, settings, deadline)
        except SettingsChangedError:
            info("TH settings changed during login, session not stored")
            return None


def _load(shared_state, settings):
    """The stored session for these settings and the raw value read; never writes."""
    host, user, password = settings
    raw = _db(shared_state).retrieve(hostname)
    if raw is None:
        return None, None
    decoded = _decode(raw, host, _account(host, user, password))
    if decoded is None:
        return None, raw
    return _restore(shared_state, host, *decoded), raw


def _load_or_login(shared_state, settings, deadline):
    """Under the renewal lock: the stored session, or a new login replacing it."""
    _confirm_settings(shared_state, settings)
    sess, raw = _load(shared_state, settings)
    if sess is not None:
        return sess
    if raw is not None:
        # legacy, other origin or account, tampered, or all cookies expired;
        # still the value read above, since every writer holds this lock
        _drop_if(shared_state, raw)
        debug("TH stored session discarded")
    return _login_and_store(shared_state, settings, deadline)


def retrieve_and_validate_session(shared_state, deadline=None, settings=None):
    """Return the stored TH session, or log in when it is missing or unusable."""
    if settings is None:
        settings, reason = _settings(shared_state)
        if settings is None:
            debug(f"TH not usable: {reason}")
            return None
    sess, _ = _load(shared_state, settings)
    if sess is not None:
        return sess
    with _renewal_lock(shared_state, deadline):
        return _load_or_login(shared_state, settings, deadline)


def _renew(shared_state, settings, stale_generation, deadline):
    """A fresh session after ``stale_generation`` expired, logging in at most once."""
    with _renewal_lock(shared_state, deadline):
        _confirm_settings(shared_state, settings)
        current, _ = _load(shared_state, settings)
        if current is not None and current.th_generation != stale_generation:
            return current
        if stale_generation is not None:
            _drop_if(shared_state, stale_generation)
        info("TH session expired, logging in again")
        return _load_or_login(shared_state, settings, deadline)


def invalidate_session(shared_state, generation=None):
    """Remove the stored session; with ``generation``, only while it is that one."""
    with _renewal_lock(shared_state, None):
        if generation is None:
            _db(shared_state).delete(hostname)
            debug("TH session marked as invalid!")
        else:
            _drop_if(shared_state, generation)


def _save_cookies(shared_state, sess, settings, deadline):
    """Store rotated cookies, or drop the record once the host removed them all.

    Nothing is written when another worker replaced the session meanwhile.
    """
    host, user, password = settings
    cookies = _host_cookies(sess, host)
    if cookies == getattr(sess, "th_cookies", None):
        return
    generation = getattr(sess, "th_generation", None)
    try:
        with _renewal_lock(shared_state, deadline):
            _confirm_settings(shared_state, settings)
            raw = _db(shared_state).retrieve(hostname)
            if generation is None or _generation_of(raw) != generation:
                debug("TH session changed meanwhile, not storing older cookies")
                return
            if not cookies:
                _drop_if(shared_state, generation)
                sess.th_cookies = []
                return
            _store(shared_state, sess, host, _account(host, user, password))
    except (DeadlineError, SettingsChangedError):
        debug("TH cookies not stored")


def fetch_via_requests_session(
    shared_state,
    method: str,
    target_url: str,
    post_data: dict = None,
    get_params: dict = None,
    timeout: int | None = None,
    deadline: float | None = None,
):
    """Request a TH page with the stored session, logging in once more if it expired.

    ``deadline`` is a ``time.monotonic()`` value covering login, redirects,
    renewal and body; ``timeout`` caps each single request. The settings are
    read once; a change before a request, login or write raises
    SettingsChangedError (a SkippedSiteError).
    """
    cap = SESSION_REQUEST_TIMEOUT_SECONDS if timeout is None else timeout
    settings, reason = _settings(shared_state)
    if settings is None:
        raise SkippedSiteError(f"Site '{hostname}' not usable ({reason})")
    host = settings[0]
    _check_url(target_url, host)
    _remaining(deadline)
    method = method.upper()

    sess = retrieve_and_validate_session(shared_state, deadline, settings)
    for attempt in range(2):
        if not sess:
            raise SkippedSiteError(
                f"Site '{hostname}' not usable (login failed or no credentials)"
            )
        _confirm_settings(shared_state, settings)
        r = _request(
            sess,
            host,
            method,
            target_url,
            deadline,
            data=None if method == "GET" else post_data,
            params=get_params if method == "GET" else None,
            cap=cap,
        )
        if not is_session_expired(r, host):
            r.raise_for_status()
            _save_cookies(shared_state, sess, settings, deadline)
            return r
        stale = getattr(sess, "th_generation", None)
        if attempt == 0:
            sess = _renew(shared_state, settings, stale, deadline)
        else:
            with _renewal_lock(shared_state, deadline):
                if stale is not None:
                    _drop_if(shared_state, stale)

    mark_hostname_issue(hostname, "session", "Session expired after new login")
    raise SessionExpiredError("TH still shows its login page after a new login")
