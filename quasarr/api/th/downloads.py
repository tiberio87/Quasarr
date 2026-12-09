# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH grabs, the waiting state and its checks, on Quasarr's own queue.

A grab goes through Quasarr's native download flow. When TH already shows the
release's links to the user's account, they go to JDownloader like any other
source's links. Otherwise the package waits in the protected queue; its usual
notification links the release's TH page. Once the user has thanked it there
by hand, the watcher finds the links on its own: it reads one waiting page at
a time with growing pauses, so it needs no visit to Quasarr's UI (Retry on the
TH action page does the same read at once). Quasarr never thanks and never
sends anything to TH besides reading the content page.
"""

import json
import threading
import time
from html import escape
from urllib.parse import quote

from bottle import HTTPResponse, request, response

import quasarr.providers.html_images as images
from quasarr.downloads import (
    classify_links,
    download,
    fail,
    store_protected_links,
    submit_final_download_urls,
)
from quasarr.providers.auth import require_api_key
from quasarr.providers.html_templates import render_centered_html
from quasarr.providers.log import debug, info
from quasarr.providers.notifications import update_release_notification
from quasarr.providers.notifications.helpers.notification_types import NotificationType
from quasarr.providers.sessions import th as th_session
from quasarr.providers.statistics import StatsHelper
from quasarr.search.sources import th_download, th_metadata

# how a grab from the TH page presents itself to the native download flow
REQUEST_FROM = "Quasarr/TH"
DOWNLOAD_CATEGORIES = {"movies": "movies", "shows": "tv"}


def _protected(shared_state, package_id):
    raw = shared_state.get_db("protected").retrieve(package_id)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def _th_link(data):
    for link in (data or {}).get("links") or []:
        if isinstance(link, (list, tuple)) and len(link) > 1:
            if link[1] == th_download.MANUAL_MIRROR:
                return link[0]
    return None


def _failure_reason(shared_state, package_id):
    raw = shared_state.get_db("failed").retrieve(package_id)
    try:
        blob = json.loads(raw)
        blob = json.loads(blob) if isinstance(blob, str) else blob
        return blob.get("error")
    except (TypeError, ValueError, AttributeError):
        return None


def grab(shared_state, data):
    """Hand one TH release to the native download flow; returns a state dict."""
    if not th_download.downloads_enabled(shared_state):
        raise th_download.DownloadsDisabledError("TH downloads are disabled")
    if not isinstance(data, dict):
        raise ValueError("Invalid JSON payload")
    category = DOWNLOAD_CATEGORIES.get(data.get("category"))
    title = " ".join(str(data.get("title") or "").split())[:300]
    if not category or not title:
        raise ValueError("Category and title are required")
    host = th_session.canonical_host(
        shared_state.values["config"]("Hostnames").get(th_download.hostname)
    )
    if not host:
        raise ValueError("TH hostname missing or invalid")
    url = th_download.release_url(
        host, data.get("media_path"), str(data.get("release_id") or "")
    )
    size = data.get("size")
    size_mb = size // (1024 * 1024) if type(size) is int and size > 0 else None  # noqa: E721
    imdb_id = data.get("imdb_id")
    imdb_id = imdb_id if isinstance(imdb_id, str) and imdb_id.startswith("tt") else None

    result = download(
        shared_state,
        REQUEST_FROM,
        category,
        title,
        url,
        size_mb,
        "",
        imdb_id,
        th_download.hostname,
    )
    package_id = result.get("package_id")
    if package_id and _protected(shared_state, package_id):
        return {"state": "waiting", "package_id": package_id}
    if result.get("failed"):
        return {
            "state": "failed",
            "package_id": package_id,
            "reason": _failure_reason(shared_state, package_id),
        }
    return {"state": "sent", "package_id": package_id}


# the user's Retry and the watcher never read or send one package twice at once
_RETRY_LOCK = threading.Lock()


def retry(shared_state, package_id):
    """Read the waiting release once more; returns (state, detail)."""
    with _RETRY_LOCK:
        return _retry(shared_state, package_id)


def _retry(shared_state, package_id):
    data = _protected(shared_state, package_id)
    url = _th_link(data)
    if not url:
        return "missing", None
    title = data.get("title") or ""
    password = data.get("password") or ""
    try:
        result = th_download.read_release_links(
            shared_state, url, title, quality=th_metadata.parse_resolution(title)
        )
    except th_download.DownloadsDisabledError:
        return "disabled", None
    except Exception as e:
        info(f"TH retry for {title} failed: {type(e).__name__}")
        return "error", type(e).__name__

    if result.state == th_download.STATE_GONE or result.mismatch:
        fail(title, package_id, shared_state, reason=result.reason)
        shared_state.get_db("protected").delete(package_id)
        update_release_notification(
            shared_state,
            data,
            NotificationType.FAILED,
            details={"reason": result.reason},
        )
        return "gone", result.reason
    if result.state != th_download.STATE_READY:
        return "waiting", result.reason

    password = result.password or password
    classified = classify_links(result.links)
    if classified["direct"]:
        submitted = submit_final_download_urls(
            shared_state,
            [link[0] for link in classified["direct"]],
            title,
            password,
            package_id,
            remove_protected=True,
            notification_details={"method": "manual"},
        )
        if submitted.get("success"):
            StatsHelper(shared_state).increment_package_with_links(submitted["links"])
            return "sent", len(submitted["links"])
        return "failed", submitted.get("reason")

    # crypter containers: the native CAPTCHA flow takes over from here
    store_protected_links(
        shared_state,
        classified["auto"] + classified["protected"],
        title,
        password,
        package_id,
        size_mb=data.get("size_mb"),
        original_url=data.get("original_url"),
        imdb_id=data.get("imdb_id"),
        notifications=data.get("notifications"),
    )
    return "crypter", len(classified["auto"]) + len(classified["protected"])


# pauses between reads of one waiting page: a thank is noticed within minutes
# at first, then at most hourly while the package keeps waiting
WATCH_DELAYS = (120, 300, 600, 900, 1800, 3600)
# how often the watcher looks for a due page; it reads at most one per tick
WATCH_TICK_SECONDS = 30
# after a failed read (network, login, TH errors) TH is left alone this long
WATCH_ERROR_PAUSE_SECONDS = 600


class Watcher:
    """Reads waiting TH packages again until TH shows their links."""

    def __init__(self, shared_state):
        self.shared_state = shared_state
        self.due = {}  # package ID -> (monotonic time of the next read, step)
        self.paused_until = 0.0

    def waiting_packages(self):
        rows = self.shared_state.get_db("protected").retrieve_all_titles() or []
        waiting = []
        for package_id, raw in rows:
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if _th_link(data):
                waiting.append(package_id)
        return waiting

    def tick(self, now=None):
        """Read at most one due page; returns (package ID, state) or None."""
        now = time.monotonic() if now is None else now
        if not th_download.downloads_enabled(self.shared_state):
            return None
        waiting = self.waiting_packages()
        for package_id in list(self.due):
            if package_id not in waiting:
                del self.due[package_id]
        for package_id in waiting:
            self.due.setdefault(package_id, (now + WATCH_DELAYS[0], 0))
        if now < self.paused_until or not self.due:
            return None
        package_id, (when, step) = min(self.due.items(), key=lambda item: item[1][0])
        if when > now:
            return None
        state, detail = retry(self.shared_state, package_id)
        if state in ("waiting", "error"):
            step = min(step + 1, len(WATCH_DELAYS) - 1)
            self.due[package_id] = (now + WATCH_DELAYS[step], step)
            if state == "error":
                self.paused_until = now + WATCH_ERROR_PAUSE_SECONDS
        else:
            self.due.pop(package_id, None)
        debug(f"TH watcher read {package_id}: {state}")
        if state == "sent":
            info(f"TH links of {package_id} appeared and went to JDownloader")
        return package_id, state

    def run(self):
        while True:
            time.sleep(WATCH_TICK_SECONDS)
            try:
                self.tick()
            except Exception as e:
                info(f"TH watcher check failed: {type(e).__name__}")


def start_watcher(shared_state):
    thread = threading.Thread(
        target=Watcher(shared_state).run, name="th-watcher", daemon=True
    )
    thread.start()
    return thread


def _button(label, onclick, kind="secondary"):
    cls = "btn-primary" if kind == "primary" else "btn-secondary"
    return f'<button type="button" class="{cls}" onclick="{escape(onclick)}">{escape(label)}</button>'


def _header():
    return f'<h1><img src="{images.logo}" type="image/webp" alt="Quasarr logo" class="logo"/>Quasarr</h1>'


def _message_page(message):
    back = _button("Back", "location.href='/'")
    return render_centered_html(f"{_header()}<p>{escape(message)}</p><p>{back}</p>")


def manual_page(shared_state, package_id, message=None, bad=False):
    data = _protected(shared_state, package_id)
    url = _th_link(data)
    header = _header()
    if not url:
        return _message_page(message or "Package not found or already handled.")
    host = th_session.canonical_host(
        shared_state.values["config"]("Hostnames").get(th_download.hostname)
    )
    target = th_download.parse_release_url(url, host) if host else None
    page_url = target[0] if target else None
    note = (
        f'<p class="{"th-bad" if bad else ""}">{escape(message)}</p>' if message else ""
    )
    open_button = (
        f'<p><a class="btn-primary" href="{escape(page_url)}" target="_blank" '
        f'rel="noopener noreferrer">Open the release on TH</a></p>'
        if page_url
        else "<p>The TH hostname changed; this package cannot be opened.</p>"
    )
    title = escape(data.get("title") or "")
    delete_target = (
        f"/captcha/delete/{quote(package_id)}?title={quote(data.get('title') or '')}"
    )
    return render_centered_html(f"""
    {header}
    <h2>TH: your action is needed</h2>
    <p><b>{title}</b></p>
    <p>TH shows this release's download links only to accounts that thanked it.
    Quasarr does not thank for you. Open the release on TH, thank it yourself
    with your account. Quasarr checks the page again on its own and sends the
    links TH shows to JDownloader; Retry checks it right now.</p>
    {note}
    {open_button}
    <form method="post" action="/th/manual/retry">
      <input type="hidden" name="package_id" value="{escape(package_id)}">
      <button type="submit" class="btn-primary">Retry</button>
    </form>
    <p>{_button("Delete Package", f"location.href='{delete_target}'")}</p>
    <p>{_button("Back", "location.href='/'")}</p>
    """)


def setup_th_download_routes(app, shared_state):
    @app.post("/api/th/grab")
    @require_api_key
    def th_grab():
        response.content_type = "application/json"
        try:
            result = grab(shared_state, request.json)
        except th_download.DownloadsDisabledError as e:
            response.status = 403
            return {"success": False, "error": str(e)}
        except ValueError as e:
            response.status = 400
            return {"success": False, "error": str(e)}
        return {"success": True, **result}

    @app.get("/th/manual")
    def th_manual():
        return manual_page(shared_state, request.query.get("package_id") or "")

    @app.post("/th/manual/retry")
    def th_manual_retry():
        package_id = request.forms.get("package_id") or ""
        state, detail = retry(shared_state, package_id)
        if state == "sent":
            return _message_page(f"Sent {int(detail)} links to JDownloader.")
        if state == "crypter":
            raise HTTPResponse(
                status=303,
                headers={"Location": f"/captcha?package_id={quote(package_id)}"},
            )
        messages = {
            "missing": None,
            "disabled": "TH downloads are disabled; nothing was read or sent.",
            "waiting": f"Still waiting: {detail}",
            "error": f"TH could not be read ({detail}). Try again later.",
            "gone": f"The release is gone from TH ({detail}); the package failed.",
            "failed": f"JDownloader did not take the links: {detail}",
        }
        return manual_page(
            shared_state, package_id, messages.get(state), bad=state != "waiting"
        )
