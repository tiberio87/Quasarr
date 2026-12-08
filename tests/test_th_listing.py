# -*- coding: utf-8 -*-

import socket
import threading
import time
import unittest
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter

from quasarr.constants import SEARCH_CAT_MOVIES, SEARCH_CAT_SHOWS
from quasarr.providers.utils import convert_to_mb, is_valid_release
from quasarr.search.sources import th_listing
from quasarr.search.sources.helpers.search_release import ReleaseDetails
from quasarr.search.sources.th_listing import read_listing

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

# where the routing adapter sends requests for HOST
MOCK = {"port": None}
_RealSession = requests.Session


def row(release_id, name, size="1,5 GiB", published="2026-01-02T03:04:05Z"):
    return (
        f"<li class='rl-row' data-release-id='{release_id}' data-media-id='m-{release_id}'>"
        f"<span class='rl-row__name' title='{name}'>{name[:12]}…</span>"
        f"<div class='rl-row__meta'><a href='/m'>Synthetic</a></div>"
        f"<time datetime='{published}'>shown</time>"
        f"<div class='rl-row__specs'><span class='v1'>4K</span><span class='v2'>HDR10</span>"
        f"<span class='v3'>x265</span></div>"
        f"<span class='rl-cell--langs' title='ITA, ENG'>IT EN</span>"
        f"<span class='rl-cell--size'>{size}</span></li>"
    )


def list_page(rows, current=None, total=None):
    pages = (
        f"<nav class='rl__pages' aria-label='Pagina {current} di {total}'></nav>"
        if current
        else ""
    )
    return f"<html><body><ol class='rl__list'>{''.join(rows)}</ol>{pages}</body></html>"


class MockSite:
    """State of the local TH stand-in: sessions, pages and forced failures."""

    def __init__(self):
        self.sessions = set()
        self.pages = {}
        self.status = {}
        self.delay = {}
        self.always_login = False
        self.logins = 0
        self.requests = []

    def expire_sessions(self):
        self.sessions.clear()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    @property
    def site(self):
        return self.server.site

    def _send(self, status, body="", headers=()):
        try:
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            for key, value in headers:
                self.send_header(key, value)
            data = body.encode("utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _logged_in(self):
        cookies = self.headers.get("Cookie", "")
        sids = [c.split("=", 1)[1] for c in cookies.split("; ") if c.startswith("sid=")]
        return any(sid in self.site.sessions for sid in sids)

    def do_POST(self):
        self.site.requests.append(("POST", self.path))
        length = int(self.headers.get("Content-Length", 0))
        form = parse_qs(self.rfile.read(length).decode("utf-8"))
        path = urlsplit(self.path).path
        if path != "/accedi":
            return self._send(404)
        if form.get("login") == [USER] and form.get("password") == [PASSWORD]:
            self.site.logins += 1
            sid = f"synthetic-{self.site.logins}"
            self.site.sessions.add(sid)
            cookie = f"sid={sid}; Path=/; HttpOnly; Secure; SameSite=Lax"
            return self._send(302, headers=[("Location", "/"), ("Set-Cookie", cookie)])
        return self._send(200, LOGIN_HTML)

    def do_GET(self):
        self.site.requests.append(("GET", self.path))
        parts = urlsplit(self.path)
        if parts.path == "/":
            return self._send(200, HOME_HTML if self._logged_in() else PUBLIC_HTML)
        if parts.path == "/accedi":
            return self._send(200, LOGIN_HTML)
        if parts.path == "/list":
            if parts.path in self.site.delay:
                time.sleep(self.site.delay[parts.path])
            page = int(parse_qs(parts.query).get("page", ["1"])[0])
            if (parts.path, page) in self.site.status:
                return self._send(self.site.status[(parts.path, page)], "failure")
            if self.site.always_login or not self._logged_in():
                return self._send(302, headers=[("Location", "/accedi?next=%2Flist")])
            if page not in self.site.pages:
                return self._send(404, "missing")
            return self._send(200, self.site.pages[page])
        return self._send(404, "missing")


class RouteToMock(HTTPAdapter):
    """Sends requests for HOST to the local mock; anything else fails the test."""

    def send(self, request, **kwargs):
        parts = urlsplit(request.url)
        if parts.hostname != HOST:
            raise AssertionError(f"Request outside the mock: {parts.hostname}")
        routed = request.copy()
        routed.url = urlunsplit(
            ("http", f"127.0.0.1:{MOCK['port']}", parts.path, parts.query, "")
        )
        response = super().send(routed, **kwargs)
        response.url = request.url
        response.request = request
        return response


class RoutedSession(_RealSession):
    def __init__(self):
        super().__init__()
        adapter = RouteToMock()
        self.mount("https://", adapter)
        self.mount("http://", adapter)


class FakeConfigSection:
    def __init__(self, data):
        self.data = dict(data)

    def get(self, key):
        return self.data.get(key)

    def save(self, key, value):
        self.data[key] = value


class FakeTable:
    def __init__(self):
        self.data = {}

    def retrieve(self, key):
        return self.data.get(key)

    def update_store(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


def make_shared_state(password=PASSWORD):
    th_section = FakeConfigSection({"user": USER, "password": password})
    tables = {"sessions": FakeTable(), "skip_login": FakeTable()}

    def config(section):
        if section == "Hostnames":
            return {"th": HOST}
        if section == "TH":
            return th_section
        return {}

    return SimpleNamespace(
        values={
            "config": config,
            "user_agent": "UnitTestAgent/1.0",
            "database": lambda table: tables[table],
        }
    )


def page_url(number):
    return f"https://{HOST}/list?page={number}"


def closed_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def use_temp_crypto(test):
    """Give Quasarr's config key a temporary Quasarr.db for the test."""
    import os
    import tempfile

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


class MockServerTestCase(unittest.TestCase):
    def setUp(self):
        use_temp_crypto(self)
        self.site = MockSite()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.server.site = self.site
        MOCK["port"] = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, args=(0.05,), daemon=True
        )
        self.thread.start()

        patches = [
            patch("requests.Session", RoutedSession),
            patch("quasarr.providers.sessions.th.mark_hostname_issue"),
            patch("quasarr.providers.sessions.th.clear_hostname_issue"),
            patch("quasarr.providers.sessions.th.info"),
        ]
        self.mocks = [p.start() for p in patches]
        self.mark = self.mocks[1]
        for p in patches:
            self.addCleanup(p.stop)
        self.state = make_shared_state()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def read(self, **kwargs):
        return read_listing(self.state, page_url, **kwargs)

    def ids(self, listing):
        return [record["th"]["release_id"] for record in listing.records]

    def assertNoLogout(self):
        self.assertFalse(any("/esci" in path for _, path in self.site.requests))


class ThListingFlowTests(MockServerTestCase):
    def test_login_then_pages_with_dedup(self):
        self.site.pages = {
            1: list_page(
                [
                    row("a", "Synthetic.Movie.2024.2160p"),
                    row("b", "Synthetic.Show.S01E02.720p"),
                ],
                1,
                2,
            ),
            2: list_page(
                [
                    row("b", "Synthetic.Show.S01E02.720p"),
                    row("c", "Synthetic.Show.S02.1080p"),
                ],
                2,
                2,
            ),
        }
        listing = self.read(max_pages=5)

        self.assertEqual(th_listing.STATUS_OK, listing.status)
        self.assertEqual(["a", "b", "c"], self.ids(listing))
        self.assertEqual(1, listing.duplicates)
        self.assertEqual((2, 2), (listing.pages_read, listing.total_pages))
        self.assertFalse(listing.truncated)
        self.assertEqual(1, self.site.logins)
        self.assertEqual(
            [
                ("POST", "/accedi?next=%2F"),
                ("GET", "/"),
                ("GET", "/list?page=1"),
                ("GET", "/list?page=2"),
            ],
            self.site.requests,
        )
        self.assertNoLogout()

    def test_stored_session_is_reused(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        self.read()
        self.read()
        self.assertEqual(1, self.site.logins)

    def test_page_limit_marks_truncated(self):
        self.site.pages = {
            n: list_page([row(f"r{n}", f"Synthetic.Movie.{n}.2024")], n, 3)
            for n in (1, 2, 3)
        }
        listing = self.read(max_pages=2)
        self.assertEqual(["r1", "r2"], self.ids(listing))
        self.assertTrue(listing.truncated)
        self.assertEqual(3, listing.total_pages)

    def test_stops_without_pagination(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        listing = self.read(max_pages=3)
        self.assertEqual(1, listing.pages_read)
        self.assertFalse(listing.truncated)

    def test_empty_second_page_ends_reading(self):
        self.site.pages = {
            1: list_page([row("a", "Synthetic.Movie.2024")], 1, 2),
            2: list_page([], 2, 2),
        }
        listing = self.read(max_pages=3)
        self.assertEqual(th_listing.STATUS_OK, listing.status)
        self.assertEqual(["a"], self.ids(listing))

    def test_passed_deadline_reads_nothing(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        listing = self.read(deadline=time.monotonic() - 1)
        self.assertEqual(th_listing.STATUS_DEADLINE, listing.status)
        self.assertEqual([], self.site.requests)


class ThListingSessionTests(MockServerTestCase):
    def test_expired_session_logs_in_again(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        self.read()
        self.site.expire_sessions()

        listing = self.read()

        self.assertEqual(th_listing.STATUS_OK, listing.status)
        self.assertEqual(2, self.site.logins)
        self.assertNoLogout()

    def test_rejected_login_is_unavailable(self):
        self.state = make_shared_state(password="wrong")
        listing = self.read()

        self.assertEqual(th_listing.STATUS_UNAVAILABLE, listing.status)
        self.assertEqual([("POST", "/accedi?next=%2F")], self.site.requests)

    def test_login_page_after_new_login_is_session_expired(self):
        self.site.always_login = True
        listing = self.read()

        self.assertEqual(th_listing.STATUS_SESSION_EXPIRED, listing.status)
        self.assertEqual(2, self.site.logins)


class ThListingErrorTests(MockServerTestCase):
    def test_http_errors_keep_their_status(self):
        for code in (403, 404, 500, 503):
            with self.subTest(code):
                self.site.status = {("/list", 1): code}
                listing = self.read()
                self.assertEqual(th_listing.STATUS_HTTP_ERROR, listing.status)
                self.assertEqual(code, listing.http_status)
                self.assertEqual([], listing.records)

    def test_timeout_is_a_network_error(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        self.read()  # log in first, so only the list request is slow
        self.site.delay = {"/list": 1.0}

        listing = self.read(timeout=0.2)

        self.assertEqual(th_listing.STATUS_NETWORK_ERROR, listing.status)
        self.assertEqual("ReadTimeout", listing.error)

    def test_refused_connection_is_a_network_error(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        self.read()
        MOCK["port"] = closed_port()

        listing = self.read()

        self.assertEqual(th_listing.STATUS_NETWORK_ERROR, listing.status)
        self.assertEqual("ConnectionError", listing.error)

    def test_failure_on_later_page_keeps_earlier_records(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")], 1, 2)}
        self.site.status = {("/list", 2): 502}
        listing = self.read(max_pages=2)

        self.assertEqual(th_listing.STATUS_HTTP_ERROR, listing.status)
        self.assertEqual(["a"], self.ids(listing))

    def test_empty_list(self):
        self.site.pages = {1: list_page([], 1, 1)}
        listing = self.read()
        self.assertEqual(th_listing.STATUS_EMPTY, listing.status)
        self.assertEqual([], listing.records)

    def test_missing_list_is_a_markup_change(self):
        self.site.pages = {
            1: "<html><body><div class='new-layout'></div></body></html>"
        }
        listing = self.read()
        self.assertEqual(th_listing.STATUS_MISSING_LIST, listing.status)
        self.assertIn(listing.status, th_listing.MARKUP_STATUSES)

    def test_unreadable_rows_are_a_parse_error(self):
        self.site.pages = {
            1: "<html><body><ol class='rl__list'><li class='rl-row'>x</li></ol></body></html>"
        }
        listing = self.read()
        self.assertEqual(th_listing.STATUS_PARSE_ERROR, listing.status)
        self.assertEqual(1, listing.skipped_rows)

    def test_status_groups_do_not_overlap(self):
        self.assertFalse(
            set(th_listing.MARKUP_STATUSES) & set(th_listing.REQUEST_STATUSES)
        )
        for status in (th_listing.STATUS_OK, th_listing.STATUS_EMPTY):
            self.assertNotIn(
                status, th_listing.MARKUP_STATUSES + th_listing.REQUEST_STATUSES
            )


class ThRecordTests(MockServerTestCase):
    def setUp(self):
        super().setUp()
        self.site.pages = {
            1: list_page(
                [
                    row("mv", "Synthetic.Movie.2024.2160p.WEB", size="23,47 GiB"),
                    row("ep", "Synthetic.Show.S01E02E03.1080p", size="1.5 GiB"),
                    row("se", "Synthetic.Show.S01-S02.720p"),
                    row("un", "Synthetic.Thing.1080p"),
                    row(
                        "tz",
                        "Synthetic.Movie.2025",
                        published="2026-03-29T03:30:00+02:00",
                    ),
                ]
            )
        }

    def records(self, **kwargs):
        listing = self.read(**kwargs)
        self.assertEqual(th_listing.STATUS_OK, listing.status)
        return {r["th"]["release_id"]: r for r in listing.records}

    def test_sizes_follow_native_conversion(self):
        records = self.records()
        expected = convert_to_mb({"size": "23.47", "sizeunit": "GB"}) * 1024 * 1024
        self.assertEqual(expected, records["mv"]["size"])
        self.assertEqual(1536 * 1024 * 1024, records["ep"]["size"])

    def test_dates_are_rfc822_utc(self):
        records = self.records()
        self.assertEqual("+0000", records["tz"]["date"][-5:])
        self.assertEqual(
            "2026-03-29T01:30:00+00:00",
            parsedate_to_datetime(records["tz"]["date"]).isoformat(),
        )

    def test_metadata_is_kept(self):
        th = self.records()["mv"]["th"]
        self.assertEqual("2160p", th["resolution"])
        self.assertEqual(["HDR10"], th["dynamic_range"])
        self.assertEqual("x265", th["codec"])
        self.assertEqual(["ITA", "ENG"], th["languages"])
        self.assertEqual("m-mv", th["media_id"])

    def test_category_from_name(self):
        records = self.records()
        self.assertEqual(
            {
                "mv": (SEARCH_CAT_MOVIES, "name"),
                "ep": (SEARCH_CAT_SHOWS, "name"),
                "se": (SEARCH_CAT_SHOWS, "name"),
                "un": (None, None),
                "tz": (SEARCH_CAT_MOVIES, "name"),
            },
            {k: (r["category"], r["category_source"]) for k, r in records.items()},
        )
        self.assertEqual([2, 3], records["ep"]["th"]["episodes"])
        self.assertEqual([1, 2], records["se"]["th"]["seasons"])

    def test_explicit_category_wins_over_name(self):
        records = self.records(explicit_category=5040)
        for record in records.values():
            self.assertEqual(
                (SEARCH_CAT_SHOWS, "explicit"),
                (record["category"], record["category_source"]),
            )
        # the name-derived kind is still reported
        self.assertEqual("movie", records["mv"]["th"]["kind"])
        self.assertEqual("unknown", records["un"]["th"]["kind"])

    def test_unresolvable_explicit_category_falls_back_to_name(self):
        with patch.object(th_listing, "get_base_search_category_id", return_value=None):
            records = self.records(explicit_category=999999)
        self.assertEqual(
            (SEARCH_CAT_MOVIES, "name"),
            (records["mv"]["category"], records["mv"]["category_source"]),
        )


class ThNativeCompatibilityTests(MockServerTestCase):
    def test_record_lacks_only_download_fields(self):
        self.site.pages = {1: list_page([row("a", "Synthetic.Movie.2024")])}
        record = self.read().records[0]
        details = set(ReleaseDetails.__annotations__)
        self.assertEqual(set(th_listing.MISSING_DETAILS), details - set(record))
        self.assertEqual("th", record["hostname"])
        self.assertIsNone(record["imdb_id"])

    def test_native_release_filter_accepts_th_titles(self):
        accepted = [
            ("Synthetic.Movie.2024.2160p.WEB", 2000, None, None),
            ("Synthetic.Show.S01E02.1080p", 5000, 1, 2),
            ("Synthetic.Show.S01E02-E03.1080p", 5000, 1, 3),
            ("Synthetic.Show.S01E02-03.1080p", 5000, 1, 3),
            ("Synthetic.Show.S02.1080p", 5000, 2, None),
            ("Synthetic.Show.S01-S02.720p", 5000, 1, None),
        ]
        for title, category, season, episode in accepted:
            with self.subTest(title):
                self.assertTrue(
                    is_valid_release(title, category, "Synthetic", season, episode)
                )
        self.assertFalse(
            is_valid_release("Synthetic.Show.S01E02.1080p", 2000, "Synthetic Show")
        )

    def test_known_gaps_of_the_native_filter(self):
        # TH reads all of these as series; Quasarr's TV filter does not
        rejected = [
            ("Synthetic.Show.1x02.720p", None, None),
            ("Synthetic.Show.Stagione.2.720p", None, None),
            ("Synthetic.Show.S01E02E03.1080p", 1, 3),
            ("Synthetic.Show.S01E02E03.1080p", 1, 2),
            ("Synthetic.Show.S01-S02.720p", 2, None),
        ]
        for title, season, episode in rejected:
            with self.subTest((title, season, episode)):
                self.assertFalse(
                    is_valid_release(title, 5000, "Synthetic Show", season, episode)
                )

    def test_th_is_not_an_active_source(self):
        from quasarr.search.sources.templates import get_template_keys

        self.assertNotIn("th", get_template_keys())
        self.assertNotIn("th_listing", get_template_keys())
        self.assertFalse(hasattr(th_listing, "TEMPLATE"))


class SeasonModelTests(unittest.TestCase):
    def record(self, name, size="1,5 GiB"):
        from quasarr.search.sources import th_listing, th_metadata

        html = (
            "<ol class='rl__list'><li class='rl-row' data-release-id='r1'>"
            f"<span class='rl-row__name' title='{name}'>{name}</span>"
            f"<span class='rl-cell--size'>{size}</span></li></ol>"
        )
        release = th_metadata.parse_release_page(html).releases[0]
        return th_listing.to_record(release)

    def test_season_size_is_never_the_season_total(self):
        listed = int(1.5 * 1024) * 1024 * 1024
        for name in ("Synthetic.Show.Stagione.4.1080p", "Synthetic.Show.S04.1080p"):
            with self.subTest(name):
                record = self.record(name)
                self.assertIsNone(record["size"])
                self.assertEqual(listed, record["th"]["listed_size"])
                self.assertEqual("unverified", record["th"]["size_scope"])
                self.assertEqual("unverified", record["th"]["availability"])
                self.assertIsNone(record["th"]["episodes_published"])
                self.assertIsNone(record["th"]["episodes_total"])

    def test_episodes_and_movies_keep_their_size(self):
        for name, availability in (
            ("Synthetic.Show.S04E01.1080p", "episodes"),
            ("Synthetic.Show.S04E01E02.1080p", "episodes"),
            ("Synthetic.Movie.2024.1080p", None),
        ):
            with self.subTest(name):
                record = self.record(name)
                self.assertEqual(int(1.5 * 1024) * 1024 * 1024, record["size"])
                self.assertEqual("release", record["th"]["size_scope"])
                self.assertEqual(availability, record["th"]["availability"])


class SeasonAvailabilityTests(unittest.TestCase):
    def test_verified_values_only(self):
        from quasarr.search.sources.th_metadata import season_availability as av

        self.assertEqual("unverified", av())
        self.assertEqual("in_progress", av(8, 10))
        self.assertEqual("complete", av(10, 10))
        self.assertEqual("in_progress", av(8, 10, "in_progress"))
        self.assertEqual("complete", av(10, 10, "complete"))
        self.assertEqual("in_progress", av(status="in_progress"))
        self.assertEqual("complete", av(status="complete"))
        # contradictions and malformed counts are never upgraded
        for args in (
            (8, 10, "complete"),
            (10, 10, "in_progress"),
            (11, 10),
            (8, None),
            (None, 10),
            (8, 0),
            (-1, 10),
            ("8", "10"),
            (True, 10),
        ):
            with self.subTest(args):
                self.assertEqual("unverified", av(*args))
        self.assertEqual("unverified", av(status="ongoing"))


if __name__ == "__main__":
    unittest.main()
