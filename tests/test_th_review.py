# -*- coding: utf-8 -*-
"""Reproductions of the independent TH review findings (P1-P3).

Every test talks only to a local mock server; the routing adapter records the
origin of every request instead of letting it leave the machine.
"""

import base64
import os
import pickle
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from quasarr.providers.sessions import th
from quasarr.search.sources import th_listing, th_metadata

HOST = "th.invalid"
USER = "unituser"
PASSWORD = "unitpass"

HOME_HTML = (
    "<html><body><div id='user-menu-panel'><a href='/account/area'>Area</a>"
    "<a href='/esci'>Logout</a></div></body></html>"
)
PUBLIC_HTML = "<html><body><main>Synthetic public home</main></body></html>"
LOGIN_HTML = (
    "<html><body><form method='post' action='/accedi?next=%2F'>"
    "<input name='next' value='/'><input name='login'>"
    "<input name='password' type='password'></form></body></html>"
)

ROUTE = {"port": None, "seen": [], "fail": False}
_RealSession = requests.Session


def row(release_id, name, extra=""):
    return (
        f"<li class='rl-row' data-release-id='{release_id}'>"
        f"<span class='rl-row__name' title='{name}'>{name}</span>{extra}</li>"
    )


def list_page(rows, current=None, total=None):
    nav = (
        f"<nav class='rl__pages' aria-label='Pagina {current} di {total}'></nav>"
        if current
        else ""
    )
    return f"<html><body><ol class='rl__list'>{''.join(rows)}</ol>{nav}</body></html>"


class Site:
    def __init__(self):
        self.sessions = set()
        self.logins = 0
        self.requests = []
        self.pages = {}
        self.list_redirect = None
        self.list_content_type = "text/html; charset=utf-8"
        self.login_delay = 0
        self.home_delay = 0
        self.home_status = 200
        self.home_location = None
        self.always_page = None
        self.used_sids = []
        # path -> handler(request handler) for second-review scenarios
        self.custom = {}
        self.on_login = None
        self.on_list = None


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body="", headers=(), content_type="text/html"):
        try:
            self.send_response(status)
            if content_type:
                self.send_header("Content-Type", content_type)
            for key, value in headers:
                self.send_header(key, value)
            data = body.encode("utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _sid(self):
        for part in self.headers.get("Cookie", "").split("; "):
            if part.startswith("sid="):
                return part[4:]
        return None

    def do_POST(self):
        site = self.server.site
        site.requests.append(("POST", self.path))
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode("utf-8"))
        if site.login_delay:
            time.sleep(site.login_delay)
        if urlsplit(self.path).path != "/accedi":
            return self._send(404)
        if site.on_login:
            site.on_login()
        if form.get("login") == [USER] and form.get("password") == [PASSWORD]:
            site.logins += 1
            sid = f"synthetic-{site.logins}"
            site.sessions.add(sid)
            cookie = f"sid={sid}; Path=/; HttpOnly; Secure; SameSite=Lax"
            return self._send(302, headers=[("Location", "/"), ("Set-Cookie", cookie)])
        return self._send(200, LOGIN_HTML)

    def do_GET(self):
        site = self.server.site
        site.requests.append(("GET", self.path))
        parts = urlsplit(self.path)
        logged_in = self._sid() in site.sessions
        if parts.path in site.custom:
            return site.custom[parts.path](self, logged_in)
        if parts.path == "/":
            if site.home_delay:
                time.sleep(site.home_delay)
            if site.home_location:
                body = HOME_HTML if logged_in else PUBLIC_HTML
                return self._send(302, body, [("Location", site.home_location)])
            return self._send(site.home_status, HOME_HTML if logged_in else PUBLIC_HTML)
        if parts.path == "/accedi":
            return self._send(200, LOGIN_HTML)
        if parts.path == "/list":
            if site.list_redirect:
                return self._send(302, headers=[("Location", site.list_redirect)])
            if site.on_list:
                site.on_list()
            if not logged_in:
                return self._send(302, headers=[("Location", "/accedi?next=%2Flist")])
            site.used_sids.append(self._sid())
            page = int(parse_qs(parts.query).get("page", ["1"])[0])
            if site.always_page is not None:
                page = site.always_page
            body = site.pages.get(page, "")
            return self._send(200, body, content_type=site.list_content_type)
        return self._send(200, "<html><body>other origin</body></html>")


class Recorder(HTTPAdapter):
    """Sends every request to the local mock and records its real origin."""

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        ROUTE["seen"].append((parts.scheme, parts.hostname, parts.port, parts.path))
        if ROUTE.get("fail"):
            raise requests.ConnectionError(f"cannot reach {request.url}")
        routed = request.copy()
        routed.url = urlunsplit(
            ("http", f"127.0.0.1:{ROUTE['port']}", parts.path, parts.query, "")
        )
        response = super().send(routed, **kwargs)
        response.url = request.url
        response.request = request
        return response


class RecordingSession(_RealSession):
    def __init__(self):
        super().__init__()
        adapter = Recorder()
        self.mount("https://", adapter)
        self.mount("http://", adapter)


class Section:
    def __init__(self, data):
        self.data = dict(data)

    def get(self, key):
        return self.data.get(key)

    def save(self, key, value):
        self.data[key] = value


class Table:
    def __init__(self):
        self.data = {}
        self.lock = threading.Lock()

    def retrieve(self, key):
        return self.data.get(key)

    def update_store(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


def make_state(host=HOST, user=USER, password=PASSWORD):
    hostnames = Section({"th": host})
    creds = Section({"user": user, "password": password})
    tables = {"sessions": Table(), "skip_login": Table()}

    def config(section):
        return {"Hostnames": hostnames, "TH": creds}.get(section, Section({}))

    return SimpleNamespace(
        values={
            "config": config,
            "user_agent": "UnitTestAgent/1.0",
            "database": lambda table: tables[table],
        }
    )


def use_temp_crypto(test):
    """Give Quasarr's config key a temporary Quasarr.db for the test."""
    from quasarr.providers import shared_state
    from quasarr.storage import config

    tmp = tempfile.TemporaryDirectory()
    saved = shared_state.values, shared_state.lock
    shared_state.values = {"dbfile": os.path.join(tmp.name, "Quasarr.db")}
    shared_state.lock = None
    config._encryption_params.clear()

    def restore():
        shared_state.values, shared_state.lock = saved
        config._encryption_params.clear()
        tmp.cleanup()

    test.addCleanup(restore)
    return tmp.name


class ReviewCase(unittest.TestCase):
    def setUp(self):
        self.tmpdir = use_temp_crypto(self)
        self.site = Site()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.site = self.site
        ROUTE["port"] = self.server.server_address[1]
        ROUTE["seen"] = []
        ROUTE["fail"] = False
        threading.Thread(
            target=self.server.serve_forever, args=(0.05,), daemon=True
        ).start()
        self.logs = []
        record = lambda message, *a, **k: self.logs.append(str(message))  # noqa: E731
        patches = [
            patch("requests.Session", RecordingSession),
            patch("quasarr.providers.sessions.th.mark_hostname_issue"),
            patch("quasarr.providers.sessions.th.clear_hostname_issue"),
            patch("quasarr.providers.sessions.th.info", side_effect=record),
            patch("quasarr.providers.sessions.th.debug", side_effect=record),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.state = make_state()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def origins(self):
        return {(scheme, host, port) for scheme, host, port, _ in ROUTE["seen"]}

    def assertOnlyTh(self):
        self.assertEqual({("https", HOST, None)}, self.origins())


# --- P1 #1: requests leave the TH origin -------------------------------------


class OriginTests(ReviewCase):
    def test_off_origin_target_is_refused_before_any_request(self):
        th.create_and_persist_session(self.state)
        ROUTE["seen"] = []
        for target in (
            "https://other.invalid/list",
            "http://th.invalid/list",
            "https://th.invalid:8443/list",
            "https://sub.th.invalid/list",
        ):
            with self.subTest(target), self.assertRaises(th.OriginError):
                th.fetch_via_requests_session(self.state, "GET", target)
        self.assertEqual([], ROUTE["seen"])

    def test_off_origin_redirect_is_not_followed(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        th.create_and_persist_session(self.state)
        for location in ("https://other.invalid/x", "http://th.invalid/list"):
            with self.subTest(location):
                self.site.list_redirect = location
                with self.assertRaises(th.OriginError):
                    th.fetch_via_requests_session(
                        self.state, "GET", "https://th.invalid/list"
                    )
        self.assertOnlyTh()

    def test_listing_reports_off_origin_redirect(self):
        self.site.list_redirect = "https://other.invalid/x"
        listing = th_listing.read_listing(
            self.state, lambda n: f"https://{HOST}/list?page={n}"
        )
        self.assertEqual(th_listing.STATUS_ORIGIN_ERROR, listing.status)
        self.assertOnlyTh()


# --- P1 #2: pickle in the session restore path -------------------------------


_EXECUTED = []


def _record_execution(value):
    _EXECUTED.append(value)


class _Payload:
    def __reduce__(self):
        return (_record_execution, ("executed",))


class PickleTests(ReviewCase):
    def test_stored_value_is_never_unpickled(self):
        _EXECUTED.clear()
        legacy = base64.b64encode(pickle.dumps(_Payload())).decode()
        self.state.values["database"]("sessions").update_store("th", legacy)

        th.retrieve_and_validate_session(self.state)

        self.assertEqual([], _EXECUTED)

    def test_legacy_value_is_dropped_and_replaced(self):
        legacy = base64.b64encode(pickle.dumps({"synthetic": 1})).decode()
        self.state.values["database"]("sessions").update_store("th", legacy)

        self.assertIsNotNone(th.retrieve_and_validate_session(self.state))

        stored = self.state.values["database"]("sessions").retrieve("th")
        self.assertNotEqual(legacy, stored)
        self.assertEqual(1, self.site.logins)

    def test_stored_session_does_not_expose_cookie(self):
        th.create_and_persist_session(self.state)
        stored = self.state.values["database"]("sessions").retrieve("th")
        self.assertNotIn("synthetic-1", stored)
        prefix, generation, encrypted = stored.split(":", 2)
        self.assertEqual("th2", prefix)
        self.assertNotIn(b"synthetic-1", base64.b64decode(encrypted))
        self.assertNotIn(USER, stored)
        self.assertNotIn(PASSWORD, stored)


# --- P2 #3: account change, origin binding, skip_login -----------------------


class AccountTests(ReviewCase):
    def test_changed_password_drops_old_session(self):
        th.create_and_persist_session(self.state)
        self.state.values["config"]("TH").save("password", "other-pass")

        result = th.retrieve_and_validate_session(self.state)

        self.assertIsNone(result)  # the new password is rejected by the mock
        self.assertIsNone(self.state.values["database"]("sessions").retrieve("th"))

    def test_changed_user_drops_old_session(self):
        th.create_and_persist_session(self.state)
        self.state.values["config"]("TH").save("user", "otheruser")
        self.assertIsNone(th.retrieve_and_validate_session(self.state))
        self.assertIsNone(self.state.values["database"]("sessions").retrieve("th"))

    def test_unchanged_credentials_reuse_session(self):
        th.create_and_persist_session(self.state)
        self.assertIsNotNone(th.retrieve_and_validate_session(self.state))
        self.assertEqual(1, self.site.logins)

    def test_changed_host_drops_old_session(self):
        th.create_and_persist_session(self.state)
        self.state.values["config"]("Hostnames").save("th", "other.th.invalid")
        ROUTE["seen"] = []

        th.retrieve_and_validate_session(self.state)

        # the old cookie is never sent to the new host: a fresh login happens
        self.assertEqual({("https", "other.th.invalid", None)}, self.origins())
        self.assertEqual(2, self.site.logins)

    def test_cross_process_lock_file_is_used(self):
        self.state.values["dbfile"] = os.path.join(self.tmpdir, "Quasarr.db")
        self.assertIsNotNone(th.create_and_persist_session(self.state))
        self.assertTrue(
            os.path.exists(os.path.join(self.tmpdir, "Quasarr.db.th-session.lock"))
        )

    def test_skip_login_blocks_direct_login(self):
        self.state.values["database"]("skip_login").update_store("th", "true")
        self.assertIsNone(th.create_and_persist_session(self.state))
        self.assertEqual([], ROUTE["seen"])


# --- P2 #4: concurrent renewals and stale writes -----------------------------


class ConcurrencyTests(ReviewCase):
    def test_concurrent_expiry_logs_in_once(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        th.create_and_persist_session(self.state)
        self.site.sessions.clear()
        self.site.login_delay = 0.2
        barrier = threading.Barrier(3)
        errors = []

        def worker():
            barrier.wait()
            try:
                th.fetch_via_requests_session(
                    self.state, "GET", "https://th.invalid/list"
                )
            except Exception as e:  # pragma: no cover - reported below
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual([], errors)
        self.assertEqual(2, self.site.logins)

    def test_stale_response_does_not_overwrite_newer_session(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        th.create_and_persist_session(self.state)
        stale = th.retrieve_and_validate_session(self.state)
        th.create_and_persist_session(self.state)  # newer session, sid 2

        with patch.object(th, "retrieve_and_validate_session", return_value=stale):
            th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/list")
        self.site.used_sids.clear()
        th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/list")

        self.assertEqual(["synthetic-2"], self.site.used_sids)

    def test_stale_expiry_keeps_newer_session(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        th.create_and_persist_session(self.state)
        stale = th.retrieve_and_validate_session(self.state)
        self.site.sessions.discard("synthetic-1")
        th.create_and_persist_session(self.state)  # renewed by someone else

        with patch.object(th, "retrieve_and_validate_session", return_value=stale):
            th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/list")

        self.assertEqual(2, self.site.logins)
        self.assertIsNotNone(self.state.values["database"]("sessions").retrieve("th"))


# --- P2 #5: overall budget, including login and renewal ----------------------


class BudgetTests(ReviewCase):
    def test_login_respects_the_deadline(self):
        self.site.login_delay = 0.4
        self.site.home_delay = 0.4
        started = time.monotonic()
        with self.assertRaises(th.DeadlineError):
            th.fetch_via_requests_session(
                self.state,
                "GET",
                "https://th.invalid/list",
                deadline=time.monotonic() + 0.5,
            )
        self.assertLess(time.monotonic() - started, 0.75)

    def test_listing_budget_covers_renewal(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        th.create_and_persist_session(self.state)
        self.site.sessions.clear()
        self.site.login_delay = 0.6
        started = time.monotonic()
        listing = th_listing.read_listing(
            self.state,
            lambda n: f"https://{HOST}/list?page={n}",
            deadline=time.monotonic() + 0.3,
        )
        self.assertLess(time.monotonic() - started, 0.55)
        self.assertEqual(th_listing.STATUS_DEADLINE, listing.status)


# --- P2 #6: host validation and verification status --------------------------


class HostValidationTests(ReviewCase):
    def test_malformed_hosts_send_nothing(self):
        for host in (
            "th.invalid/path",
            "th.invalid:8443",
            "user@th.invalid",
            "https://th.invalid",
            "th.invalid?x=1",
            "th invalid",
            "-th.invalid",
            "localhost",
            "",
        ):
            with self.subTest(host):
                state = make_state(host=host)
                self.assertIsNone(th.create_and_persist_session(state))
        self.assertEqual([], ROUTE["seen"])

    def test_host_is_canonicalized(self):
        self.assertEqual("th.invalid", th.canonical_host(" TH.Invalid. "))
        self.assertIsNone(th.canonical_host("th.invalid/x"))

    def test_verification_needs_2xx(self):
        self.site.home_location = "/"
        self.assertIsNone(th.create_and_persist_session(self.state))


# --- P2 #7: expiry detection --------------------------------------------------


class ExpiryDetectionTests(ReviewCase):
    def response(self, status=200, body="", headers=None, url="https://th.invalid/x"):
        r = requests.Response()
        r.status_code = status
        r._content = body.encode()
        r.headers.update(headers or {})
        r.url = url
        return r

    def test_malformed_location_does_not_raise(self):
        r = self.response(302, headers={"Location": "http://["})
        self.assertFalse(th.is_session_expired(r, HOST))

    def test_login_form_without_or_with_odd_content_type(self):
        for headers in ({}, {"Content-Type": "TEXT/HTML; Charset=UTF-8"}):
            with self.subTest(headers):
                r = self.response(body=LOGIN_HTML, headers=headers)
                self.assertTrue(th.is_session_expired(r, HOST))

    def test_unrelated_form_with_generic_fields_is_no_expiry(self):
        body = (
            "<form action='/cerca'><input name='login'><input name='password'></form>"
        )
        r = self.response(body=body, headers={"Content-Type": "text/html"})
        self.assertFalse(th.is_session_expired(r, HOST))


# --- P2 #8: pagination limits and validation ---------------------------------


class PaginationTests(ReviewCase):
    def read(self, **kwargs):
        return th_listing.read_listing(
            self.state, lambda n: f"https://{HOST}/list?page={n}", **kwargs
        )

    def test_repeated_page_stops_reading(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")], 1, 5)}
        self.site.always_page = 1
        listing = self.read(max_pages=5)
        self.assertEqual(th_listing.STATUS_PAGE_MISMATCH, listing.status)
        self.assertEqual(2, listing.pages_read)
        self.assertEqual(["a"], [r["th"]["release_id"] for r in listing.records])

    def test_invalid_page_limits_are_rejected(self):
        for value in (0, -1, th_listing.MAX_PAGES + 1, 1.5, "2", True):
            with self.subTest(value), self.assertRaises(ValueError):
                self.read(max_pages=value)

    def test_huge_page_label_is_ignored(self):
        soup = th_metadata.BeautifulSoup(
            "<nav class='rl__pages' aria-label='Pagina 1 di 99999999999'></nav>",
            "html.parser",
        )
        self.assertEqual((None, None), th_metadata.parse_pagination(soup))


# --- P2 #9: numbering boundaries and ambiguous groups ------------------------


class NumberingTests(unittest.TestCase):
    def test_partial_tokens_are_not_numbering(self):
        for name in (
            "Synthetic.Show.1x02abc",
            "Synthetic.Show.S01E02abc",
            "Synthetic.Show.S01E12345",
            "Synthetic.Show.S01abc",
            "Synthetic.Show.S01-S03abc",
        ):
            with self.subTest(name):
                kind, _, _ = th_metadata.classify(name)
                # never read as a season or episode; a broken range is ambiguous
                self.assertIn(
                    kind, (th_metadata.KIND_UNKNOWN, th_metadata.KIND_AMBIGUOUS)
                )

    def test_groups_across_seasons_are_ambiguous(self):
        for name in (
            "Synthetic.Show.S01E10-S02E02.720p",
            "Synthetic.Show.S01E05.S02E01.720p",
            "Synthetic.Show.S01.S02E01.720p",
            "Synthetic.Show.1x05.2x01.720p",
        ):
            with self.subTest(name):
                kind, _, _ = th_metadata.classify(name)
                self.assertEqual(th_metadata.KIND_AMBIGUOUS, kind)

    def test_implausible_ranges_are_ambiguous(self):
        for name in ("Synthetic.Show.S01E05-02.720p", "Synthetic.Show.S03-S01.720p"):
            with self.subTest(name):
                self.assertEqual(
                    th_metadata.KIND_AMBIGUOUS, th_metadata.classify(name)[0]
                )

    def test_same_season_groups_merge(self):
        self.assertEqual(
            (th_metadata.KIND_EPISODE, [1], [1, 2]),
            th_metadata.classify("Synthetic.Show.S01E01.S01E02.720p"),
        )


# --- P3 #10: dates and dedup semantics ---------------------------------------


class _LocalizedDate(datetime):
    def strftime(self, fmt):
        return "Fr., 02 Jan. 2026 03:04:05 +0000"


class DateAndDedupTests(unittest.TestCase):
    def test_rfc_date_does_not_depend_on_locale(self):
        moment = _LocalizedDate(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)
        self.assertEqual(
            "Fri, 02 Jan 2026 03:04:05 +0000", th_listing.format_date(moment)
        )

    def test_extreme_date_keeps_the_row(self):
        html = list_page(
            [
                row(
                    "a",
                    "Synthetic.Movie.2024",
                    "<time datetime='0001-01-01T00:30:00+01:00'>x</time>",
                )
            ]
        )
        page = th_metadata.parse_release_page(html)
        self.assertEqual(th_metadata.STATUS_OK, page.status)
        self.assertIsNone(page.releases[0].published)
        self.assertEqual(0, page.row_errors)

    def test_same_page_duplicates_are_counted_as_duplicates(self):
        page = th_metadata.parse_release_page(
            list_page([row("a", "Synthetic.A.2024"), row("a", "Synthetic.B.2024")])
        )
        self.assertEqual((1, 0), (page.duplicates, page.skipped_rows))


# --- P3 #11: empty list vs incompatible rows ---------------------------------


class EmptyVsChangedTests(unittest.TestCase):
    def test_list_with_unknown_children_is_not_empty(self):
        html = "<html><body><ol class='rl__list'><li class='rl-item-v2'>x</li></ol></body></html>"
        page = th_metadata.parse_release_page(html)
        self.assertEqual(th_metadata.STATUS_UNRECOGNIZED, page.status)

    def test_whitespace_only_list_is_empty(self):
        html = "<html><body><ol class='rl__list'>\n  \n</ol></body></html>"
        self.assertEqual(
            th_metadata.STATUS_EMPTY, th_metadata.parse_release_page(html).status
        )


# --- P3 #12: real configuration round trip -----------------------------------


class ConfigRoundTripTests(unittest.TestCase):
    def setUp(self):
        from quasarr.providers import shared_state
        from quasarr.storage import config

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.shared_state = shared_state
        self.config = config
        self.saved_values, self.saved_lock = shared_state.values, shared_state.lock
        self.addCleanup(self._restore)
        shared_state.values = {
            "configfile": os.path.join(self.tmp.name, "Quasarr.ini"),
            "dbfile": os.path.join(self.tmp.name, "Quasarr.db"),
        }
        shared_state.lock = None
        config._encryption_params.clear()

    def _restore(self):
        self.shared_state.values, self.shared_state.lock = (
            self.saved_values,
            self.saved_lock,
        )
        self.config._encryption_params.clear()

    def test_th_credentials_round_trip(self):
        from quasarr.storage.config import Config

        for password in ("plain-ascii", "pässwörd-è-€", "quote\"in'side"):
            with self.subTest(password):
                Config("TH").save("password", password)
                self.config._encryption_params.clear()
                self.assertEqual(password, Config("TH").get("password"))

    def test_other_secrets_keep_previous_behavior(self):
        from quasarr.storage.config import Config

        # sections other than TH keep the historic strip and ASCII filter
        Config("API").save("key", "abc-DEF_123")
        self.assertEqual("abc-DEF_123", Config("API").get("key"))
        Config("API").save("key", "a\x00b\x07c")
        self.assertEqual("abc", Config("API").get("key"))
        Config("JDownloader").save("password", "ünïcödé")
        self.assertEqual("ncd", Config("JDownloader").get("password"))

    def test_th_hostname_survives_pruning(self):
        from quasarr.storage.config import Config

        Config("Hostnames").save("th", "th.invalid")
        Config("TH").save("user", USER)
        Config.prune_unsupported_keys(self.shared_state.values["configfile"])
        self.assertEqual("th.invalid", Config("Hostnames").get("th"))
        self.assertEqual(USER, Config("TH").get("user"))

    def test_old_ini_without_th(self):
        from quasarr.storage.config import Config

        with open(self.shared_state.values["configfile"], "w") as f:
            f.write("[Hostnames]\nal = \n\n[AL]\nuser = \npassword = \n")
        Config.prune_unsupported_keys(self.shared_state.values["configfile"])
        self.assertEqual("", Config("Hostnames").get("th"))
        self.assertEqual("", Config("TH").get("password"))


# --- P3 #13: no runtime host or IDs in logs ----------------------------------


class LogTests(ReviewCase):
    def test_transport_errors_log_no_host(self):
        state = make_state(host="secret-host.invalid")
        ROUTE["fail"] = True  # the transport error names the runtime URL
        th.create_and_persist_session(state)
        self.assertTrue(self.logs)
        self.assertFalse(any("secret-host" in line for line in self.logs))

    def test_parser_logs_no_release_ids(self):
        messages = []
        with patch.object(th_metadata, "debug", side_effect=messages.append):
            th_metadata.parse_release_page(
                list_page([row("id-123", "A.2024"), row("id-123", "B.2024")])
            )
        self.assertFalse(any("id-123" in m for m in messages))


# =============================================================================
# Second review: residual and new findings
# =============================================================================


def sqlite_state(dbfile):
    """make_state with the real SQLite DataBase and its cross-process lock file."""
    from quasarr.storage.sqlite_database import DataBase

    state = make_state()
    state.values["database"] = DataBase
    state.values["dbfile"] = dbfile
    return state


def stored(state, user=USER, password=PASSWORD, host=HOST):
    raw = state.values["database"]("sessions").retrieve("th")
    if raw is None:
        return None
    decoded = th._decode(raw, host, th._account(host, user, password))
    return None if decoded is None else {c["name"]: c["value"] for c in decoded[1]}


def sealed_record(state, sid, user=USER, password=PASSWORD):
    """The raw value TH would store for a session with cookie ``sid``."""
    sess = _RealSession()
    sess.cookies.set("sid", sid, domain=HOST, path="/")
    scratch = Table()
    th._store(
        SimpleNamespace(values={"database": lambda table: scratch}),
        sess,
        HOST,
        th._account(HOST, user, password),
    )
    return scratch.retrieve("th"), sess.th_generation


def _child_setup(port, dbfile):
    from quasarr.providers import shared_state
    from quasarr.storage import config

    ROUTE["port"] = port
    shared_state.values = {"dbfile": dbfile}
    shared_state.lock = None
    config._encryption_params.clear()
    for target in (
        patch("requests.Session", RecordingSession),
        patch.object(th, "mark_hostname_issue"),
        patch.object(th, "clear_hostname_issue"),
        patch.object(th, "info"),
        patch.object(th, "debug"),
    ):
        target.start()
    return sqlite_state(dbfile)


def _process_fetch(port, dbfile, barrier, results):
    """Child process: fetch a list page once every child reached the barrier."""
    state = _child_setup(port, dbfile)
    barrier.wait(30)
    try:
        r = th.fetch_via_requests_session(
            state,
            "GET",
            "https://th.invalid/list?page=1",
            deadline=time.monotonic() + 30,
        )
        results.put(("ok", r.status_code))
    except Exception as e:  # reported to the parent test
        results.put(("error", type(e).__name__))


def _process_login(port, dbfile, results):
    """Child process: log in and report the stored generation."""
    state = _child_setup(port, dbfile)
    sess = th.create_and_persist_session(state)
    results.put(getattr(sess, "th_generation", None))


class ProcessCase(ReviewCase):
    """Real SQLite in a temporary directory, shared by separate processes."""

    def setUp(self):
        super().setUp()
        import multiprocessing

        self.ctx = multiprocessing.get_context("spawn")
        self.dbfile = os.path.join(self.tmpdir, "Quasarr.db")
        self.state = sqlite_state(self.dbfile)

    def run_children(self, target, count, *args):
        results = self.ctx.Queue()
        processes = [
            self.ctx.Process(
                target=target, args=(ROUTE["port"], self.dbfile, *args, results)
            )
            for _ in range(count)
        ]
        for process in processes:
            process.start()
        outcomes = [results.get(timeout=90) for _ in processes]
        for process in processes:
            process.join(30)
            self.assertEqual(0, process.exitcode)
        return outcomes


class ProcessConcurrencyTests(ProcessCase):
    def test_processes_renew_an_expired_session_with_one_login(self):
        self.assertIsNotNone(th.create_and_persist_session(self.state))
        self.site.pages[1] = list_page([row("r1", "Synthetic.Movie.2024")])
        self.site.sessions.clear()  # the stored session expired on the site

        outcomes = self.run_children(_process_fetch, 3, self.ctx.Barrier(3))

        self.assertEqual([("ok", 200)] * 3, outcomes)
        self.assertEqual(2, self.site.logins)  # the first login, then one renewal
        self.assertEqual({"sid": "synthetic-2"}, stored(self.state))

    def test_processes_replace_a_legacy_value_with_one_login(self):
        self.state.values["database"]("sessions").update_store("th", "bGVnYWN5")
        self.site.pages[1] = list_page([row("r1", "Synthetic.Movie.2024")])

        outcomes = self.run_children(_process_fetch, 3, self.ctx.Barrier(3))

        self.assertEqual([("ok", 200)] * 3, outcomes)
        self.assertEqual(1, self.site.logins)
        self.assertEqual({"sid": "synthetic-1"}, stored(self.state))

    def test_older_generation_cannot_remove_a_newer_one_from_another_process(self):
        old = th.create_and_persist_session(self.state)
        [newer] = self.run_children(_process_login, 1)

        self.assertNotEqual(old.th_generation, newer)
        th.invalidate_session(self.state, old.th_generation)
        with th._renewal_lock(self.state, None):
            th._drop_if(self.state, old.th_generation)

        self.assertEqual({"sid": "synthetic-2"}, stored(self.state))


class StaleRecordRaceTests(ReviewCase):
    def test_value_replaced_between_read_and_discard_is_kept(self):
        fresh, generation = sealed_record(self.state, "synthetic-fresh")
        table = self.state.values["database"]("sessions")
        table.update_store("th", "bGVnYWN5")
        real_retrieve = table.retrieve
        calls = []

        def racing_retrieve(key):
            value = real_retrieve(key)
            if not calls:
                # another process stores its renewal right after this read
                table.update_store("th", fresh)
            calls.append(value)
            return value

        table.retrieve = racing_retrieve
        sess = th.retrieve_and_validate_session(self.state)

        self.assertEqual(generation, sess.th_generation)
        self.assertEqual(0, self.site.logins)
        self.assertEqual(fresh, real_retrieve("th"))

    def test_every_write_and_delete_holds_the_renewal_lock(self):
        table = self.state.values["database"]("sessions")
        writes = []
        real_store, real_delete = table.update_store, table.delete

        def store(key, value):
            writes.append(("store", th._thread_lock.locked()))
            real_store(key, value)

        def delete(key):
            writes.append(("delete", th._thread_lock.locked()))
            real_delete(key)

        table.update_store, table.delete = store, delete
        for value in ("bGVnYWN5", sealed_record(self.state, "x", password="old")[0]):
            with self.subTest(value[:8]):
                writes.clear()
                real_store("th", value)
                th.retrieve_and_validate_session(self.state)
                self.assertEqual([("delete", True), ("store", True)], writes)

    def test_discard_only_removes_the_value_that_was_read(self):
        fresh, generation = sealed_record(self.state, "synthetic-fresh")
        table = self.state.values["database"]("sessions")
        table.update_store("th", fresh)
        with th._renewal_lock(self.state, None):
            th._drop_if(self.state, "bGVnYWN5")
            th._drop_if(self.state, "0" * 32)
        self.assertEqual(fresh, table.retrieve("th"))
        with th._renewal_lock(self.state, None):
            th._drop_if(self.state, generation)
        self.assertIsNone(table.retrieve("th"))


class CookieRotationTests(ReviewCase):
    def setUp(self):
        super().setUp()
        self.rotations = 0

        def rotate(handler, logged_in):
            if not logged_in:
                return handler._send(302, headers=[("Location", "/accedi?next=%2F")])
            self.rotations += 1
            sid = f"rotated-{self.rotations}"
            self.site.sessions.add(sid)
            cookie = f"sid={sid}; Path=/; HttpOnly; Secure; SameSite=Lax"
            return handler._send(200, "<html></html>", [("Set-Cookie", cookie)])

        def clear(handler, logged_in):
            gone = "sid=; Path=/; Max-Age=0; HttpOnly; Secure"
            return handler._send(200, "<html></html>", [("Set-Cookie", gone)])

        self.site.custom["/rotate"] = rotate
        self.site.custom["/clear"] = clear

    def fetch_with(self, sess, path):
        with patch.object(th, "retrieve_and_validate_session", return_value=sess):
            return th.fetch_via_requests_session(
                self.state, "GET", f"https://th.invalid{path}"
            )

    def test_rotated_cookie_is_stored(self):
        th.create_and_persist_session(self.state)
        th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/rotate")
        self.assertEqual({"sid": "rotated-1"}, stored(self.state))
        # the next request sends the rotated cookie
        th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/rotate")
        self.assertEqual({"sid": "rotated-2"}, stored(self.state))

    def test_late_rotation_from_an_older_generation_is_not_stored(self):
        th.create_and_persist_session(self.state)
        first = th.retrieve_and_validate_session(self.state)
        late = th.retrieve_and_validate_session(self.state)

        self.fetch_with(first, "/rotate")
        self.fetch_with(late, "/rotate")

        self.assertEqual({"sid": "rotated-1"}, stored(self.state))

    def test_removing_the_last_cookie_removes_the_stored_session(self):
        th.create_and_persist_session(self.state)
        th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/clear")
        self.assertIsNone(self.state.values["database"]("sessions").retrieve("th"))


class SettingsConsistencyTests(ReviewCase):
    def creds(self):
        return self.state.values["config"]("TH")

    def test_password_changed_during_login_stores_nothing(self):
        self.site.on_login = lambda: self.creds().save("password", "changed")
        self.assertIsNone(th.create_and_persist_session(self.state))
        self.assertIsNone(self.state.values["database"]("sessions").retrieve("th"))

    def test_skip_login_set_during_login_stores_nothing(self):
        skip = self.state.values["database"]("skip_login")
        self.site.on_login = lambda: skip.update_store("th", "true")
        self.assertIsNone(th.create_and_persist_session(self.state))
        self.assertIsNone(self.state.values["database"]("sessions").retrieve("th"))

    def test_skip_login_is_read_under_the_lock(self):
        skip = self.state.values["database"]("skip_login")
        with th._renewal_lock(self.state, None):
            result = []
            worker = threading.Thread(
                target=lambda: result.append(th.create_and_persist_session(self.state))
            )
            worker.start()
            time.sleep(0.2)
            skip.update_store("th", "true")
        worker.join(5)
        self.assertEqual([None], result)
        self.assertEqual(0, self.site.logins)

    def test_new_account_record_survives_an_operation_of_the_old_one(self):
        th.create_and_persist_session(self.state)
        self.site.sessions.clear()
        other, _ = sealed_record(self.state, "other-account", password="changed")
        table = self.state.values["database"]("sessions")

        def switch_account():
            self.site.on_list = None
            self.creds().save("password", "changed")
            table.update_store("th", other)

        self.site.on_list = switch_account
        with self.assertRaises(th.SettingsChangedError):
            th.fetch_via_requests_session(self.state, "GET", "https://th.invalid/list")

        self.assertEqual(1, self.site.logins)
        self.assertEqual(other, table.retrieve("th"))
        listing_state = self.state
        self.assertEqual(
            {"sid": "other-account"}, stored(listing_state, password="changed")
        )


class TransportTests(ReviewCase):
    def setUp(self):
        super().setUp()

        def slow_body(handler, logged_in):
            try:
                handler.send_response(200)
                handler.send_header("Content-Type", "text/html")
                handler.send_header("Content-Length", "4000")
                handler.end_headers()
                for _ in range(200):
                    handler.wfile.write(b"<p>xxxxxxxxxxxxxx</p>")
                    handler.wfile.flush()
                    time.sleep(0.1)
            except OSError:
                pass

        def slow_headers(handler, logged_in):
            time.sleep(4)
            handler._send(200, "<html></html>")

        def big_redirect(handler, logged_in):
            handler._send(302, "x" * 5000, [("Location", "/list?page=1")])

        def location(value):
            return lambda handler, logged_in: handler._send(
                302, "", [("Location", value)]
            )

        def foreign_form(handler, logged_in):
            handler._send(
                200,
                "<html><body><form action='https://other.invalid/accedi'>"
                "<input name='login'><input name='password' type='password'>"
                "</form></body></html>",
            )

        self.site.custom.update(
            {
                "/slowbody": slow_body,
                "/slowheaders": slow_headers,
                "/bigredirect": big_redirect,
                "/badipv6": location("https://[th.invalid/x"),
                "/badport": location("https://th.invalid:99999/x"),
                "/foreignform": foreign_form,
            }
        )

    def listing(self, path, **kwargs):
        return th_listing.read_listing(
            self.state, lambda n: f"https://th.invalid{path}?page={n}", **kwargs
        )

    def test_slow_body_stops_at_the_deadline(self):
        th.create_and_persist_session(self.state)
        start = time.monotonic()
        listing = self.listing("/slowbody", deadline=start + 1.0)
        elapsed = time.monotonic() - start
        self.assertEqual(th_listing.STATUS_DEADLINE, listing.status)
        self.assertLess(elapsed, 1.6)

    def test_slow_headers_stop_at_the_deadline(self):
        th.create_and_persist_session(self.state)
        start = time.monotonic()
        listing = self.listing("/slowheaders", deadline=start + 0.8)
        elapsed = time.monotonic() - start
        self.assertEqual(th_listing.STATUS_DEADLINE, listing.status)
        self.assertLess(elapsed, 1.4)

    def test_oversized_page_keeps_earlier_records(self):
        self.site.pages[1] = list_page([row("r1", "Synthetic.Movie.2024")], 1, 2)
        self.site.pages[2] = list_page(
            [row(f"r{i}", f"Synthetic.Movie.{i}.2024") for i in range(2, 200)], 2, 2
        )
        with patch.object(th, "MAX_BODY_BYTES", 2048):
            listing = self.listing("/list", max_pages=2)
        self.assertEqual(th_listing.STATUS_TOO_LARGE, listing.status)
        self.assertEqual("ResponseTooLargeError", listing.error)
        self.assertEqual(["r1"], [r["th"]["release_id"] for r in listing.records])

    def test_oversized_redirect_body_is_bounded(self):
        th.create_and_persist_session(self.state)
        with patch.object(th, "MAX_BODY_BYTES", 2048):
            listing = self.listing("/bigredirect")
        self.assertEqual(th_listing.STATUS_TOO_LARGE, listing.status)

    def test_malformed_locations_are_origin_errors(self):
        th.create_and_persist_session(self.state)
        for path in ("/badipv6", "/badport"):
            with self.subTest(path):
                listing = self.listing(path)
                self.assertEqual(th_listing.STATUS_ORIGIN_ERROR, listing.status)
        self.assertOnlyTh()

    def test_login_form_of_another_origin_is_no_expiry(self):
        th.create_and_persist_session(self.state)
        listing = self.listing("/foreignform")
        self.assertEqual(th_listing.STATUS_MISSING_LIST, listing.status)
        self.assertEqual(1, self.site.logins)

    def test_session_record_is_authenticated(self):
        th.create_and_persist_session(self.state)
        table = self.state.values["database"]("sessions")
        raw = table.retrieve("th")
        prefix, generation, blob = raw.split(":", 2)
        data = bytearray(base64.b64decode(blob))
        data[-1] ^= 1
        tampered = f"{prefix}:{generation}:{base64.b64encode(bytes(data)).decode()}"
        account = th._account(HOST, USER, PASSWORD)
        self.assertIsNone(th._decode(tampered, HOST, account))
        # the generation is bound to the sealed record
        moved = f"{prefix}:{'f' * 32}:{blob}"
        self.assertIsNone(th._decode(moved, HOST, account))
        self.assertIsNotNone(th._decode(raw, HOST, account))
        self.assertNotIn(account, raw)


class NumberingContinuationTests(unittest.TestCase):
    def test_broken_continuations_are_ambiguous(self):
        for name in (
            "Synthetic.Show.S01E02-E03abc",
            "Synthetic.Show.1x02-03abc",
            "Synthetic.Show.S01.E02abc",
            "Synthetic.Show.Stagione.2-3000",
            "Synthetic.Show.S01-S03abc",
        ):
            with self.subTest(name):
                self.assertEqual(
                    th_metadata.KIND_AMBIGUOUS, th_metadata.classify(name)[0]
                )

    def test_resolutions_after_a_dash_are_no_continuation(self):
        for name, expected in (
            ("Synthetic.Show.S01E01-1080p", ("episode", [1], [1])),
            ("Synthetic.Show.S01E01-720p", ("episode", [1], [1])),
            ("Synthetic.Show.1x02-2160p", ("episode", [1], [2])),
            ("Synthetic.Show.S01-02.1080p", ("season", [1, 2], [])),
            ("Synthetic.Show.S01E01-03.WEB", ("episode", [1], [1, 2, 3])),
        ):
            with self.subTest(name):
                self.assertEqual(expected, th_metadata.classify(name))


class ExactSecretTests(ConfigRoundTripTests):
    EDGE_VALUES = (
        " leading",
        "trailing ",
        " no-break ",
        "joiner‍",
        '"outer quotes"',
        "'single'",
        "tab\tinside",
        "pässwörd-è-€",
        "line\nbreak",
        "é",  # 1 char: padding of 15 bytes
        "x" * 16,  # a whole padding block
    )

    def test_th_secrets_round_trip_exactly(self):
        from quasarr.storage.config import Config

        for value in self.EDGE_VALUES:
            with self.subTest(repr(value)):
                Config("TH").save("password", value)
                self.config._encryption_params.clear()
                self.assertEqual(value, Config("TH").get("password"))

    def test_other_sections_keep_the_historic_reading(self):
        import string

        from Cryptodome.Cipher import AES
        from Cryptodome.Util.Padding import pad

        from quasarr.storage.config import Config

        def historic(value):
            # the code at HEAD: strip and filter the still padded plaintext
            padded = pad(value.encode("utf-8"), AES.block_size).decode("utf-8")
            return "".join(c for c in padded.strip() if c in string.printable)

        for value in self.EDGE_VALUES:
            with self.subTest(repr(value)):
                Config("JDownloader").save("password", value)
                self.assertEqual(historic(value), Config("JDownloader").get("password"))


if __name__ == "__main__":
    unittest.main()
