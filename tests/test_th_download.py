# -*- coding: utf-8 -*-
"""TH downloads: links TH already shows, waiting state, manual retry.

Synthetic pages, a local mock site and a mocked JDownloader only.
"""

import json
import os
import re
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit
from wsgiref.util import setup_testing_defaults

from bottle import Bottle

from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_download
from tests import test_th_review as mock

HOST = "th.invalid"
URL = f"https://{HOST}/catalogo/7#release-r1"


PROMO = (
    "<aside class='ph'><ul class='ph-list'><li><a class='ph-host' "
    "href='https://promo.invalid/signup'>Account su Promo</a></li></ul></aside>"
)


def name_of(release_id):
    """The release name TH's list shows for a synthetic release."""
    return f"Synthetic.Movie.2024.{release_id}.WEB-DL-GRP.mkv"


def section(release_id, *hrefs, quality="1080p", password="", gate=None, names=None):
    """A version panel shaped like the sanitized live capture.

    Its version key carries the release names (``names``, else the default
    name of ``release_id``) as TH's does. Without links (or with ``gate``) it
    shows the thanks button instead.
    """
    key = "-".join(
        re.sub(r"[^a-z0-9]+", "-", n.lower()) for n in (names or [name_of(release_id)])
    )
    head = (
        "<div class='vx5-box'><section class='vm'><header class='vm-head'>"
        f"<h3>Synthetic Movie WEB-DL {quality}</h3></header></section></div>"
    )
    if not hrefs or gate:
        links = (
            "<div class='rel-links vx-links'><div class='ll'><div class='ll-cta'>"
            f"<button class='ll-button' data-release-key='{release_id}' data-thanks>"
            "Ringrazia e sblocca</button></div></div></div>"
        )
    else:
        cards = {}
        for h in hrefs:
            host = h.split("/")[2].split(".")[0] if "://" in h else "Internal"
            cards.setdefault(host, []).append(h)
        links = (
            "<div class='rel-links vx-links'><div class='hl' data-hl "
            f"data-hl-password='{password}'>"
            + "".join(
                f"<section class='hl-card rel-host'><span class='hl-card__name'>"
                f"{host.capitalize()}</span><a class='hl-premium' "
                f"href='https://{host}.invalid/premium'>Premium</a>"
                "<div class='hl-body' hidden><ol class='hl-list'>"
                + "".join(
                    f"<li><span class='hl-dot' data-url='{h}'></span>"
                    f"<a href='{h}' rel='noopener' target='_blank'>file</a></li>"
                    for h in group
                )
                + "</ol></div></section>"
                for host, group in cards.items()
            )
            + "</div></div>"
        )
    return (
        f"<article class='rel-panel vx5-panel' id='p-{release_id}' "
        f"data-rel-panel='0' data-version-key='{key}-webdl-{quality}'><div class='vx5-grid'>{head}"
        f"<div class='vx5-box vx5-hosts'>{links}{PROMO}</div></div></article>"
    )


def content(*sections):
    return f"<html><body><main>{''.join(sections)}</main></body></html>"


class AddressTests(unittest.TestCase):
    def test_release_url_round_trip(self):
        url = th_download.release_url(HOST, "/catalogo/7", "r1")
        self.assertEqual(URL, url)
        self.assertEqual(
            (f"https://{HOST}/catalogo/7", "r1"),
            th_download.parse_release_url(url, HOST),
        )
        self.assertEqual("th:r1", th_download.Source().get_package_identity(url))

    def test_only_content_pages_on_the_configured_host(self):
        for url in (
            "https://other.invalid/catalogo/7#release-r1",
            f"http://{HOST}/catalogo/7#release-r1",
            f"https://{HOST}:8443/catalogo/7#release-r1",
            f"https://{HOST}/catalogo/7?x=1#release-r1",
            f"https://{HOST}/download/7#release-r1",
            f"https://{HOST}/catalogo/7#other-r1",
            f"https://{HOST}/catalogo/7#release-a b",
            f"https://{HOST}/catalogo/7",
        ):
            with self.subTest(url):
                self.assertIsNone(th_download.parse_release_url(url, HOST))
        for media, release in (("/download/1", "r1"), ("/catalogo/1", "a/b")):
            with self.subTest((media, release)), self.assertRaises(ValueError):
                th_download.release_url(HOST, media, release)


class ExtractTests(unittest.TestCase):
    def extract(self, html):
        return th_download.extract_links(html, name_of("r1"), HOST)

    def test_visible_links_of_the_release_only(self):
        result = self.extract(
            content(
                section("r0", "https://rapidgator.invalid/file/other"),
                section(
                    "r1",
                    "https://rapidgator.invalid/file/one",
                    "https://rapidgator.invalid/file/one",
                    "https://ddownload.invalid/f/one",
                    "/go/1",
                    f"https://{HOST}/go/2",
                    "#",
                    "javascript:void(0)",
                ),
            )
        )
        self.assertEqual(th_download.STATE_READY, result.state)
        self.assertEqual(
            [
                ["https://rapidgator.invalid/file/one", "rapidgator"],
                ["https://ddownload.invalid/f/one", "ddownload"],
            ],
            result.links,
        )
        self.assertEqual(2, result.internal_links)

    def test_release_without_links_waits_for_the_user(self):
        result = self.extract(
            content(section("r0", "https://rapidgator.invalid/x"), section("r1"))
        )
        self.assertEqual(th_download.STATE_WAITING, result.state)
        self.assertEqual([], result.links)

    def test_unknown_layout_never_guesses(self):
        for html in (
            content(section("r0", "https://rapidgator.invalid/x")),
            content(section("r1", "/go/1", f"https://{HOST}/go/2")),
            "",
        ):
            with self.subTest(html):
                result = self.extract(html)
                self.assertEqual(th_download.STATE_UNRECOGNIZED, result.state)
                self.assertEqual([], result.links)


class EvidenceShapeTests(unittest.TestCase):
    """Panels, thanks gate, hoster cards and promotions as captured live."""

    def extract(self, html, release_id="r1", quality="1080p"):
        return th_download.extract_links(html, name_of(release_id), HOST, quality)

    def test_files_of_the_release_panel_only_without_promotions(self):
        page = content(
            section(
                "r1",
                "https://filestore.invalid/a/Movie.1080p.part1.rar",
                "https://filestore.invalid/b/Movie.1080p.part2.rar",
                "https://terabytez.invalid/c/Movie.1080p.part1.rar",
                password="pw-synthetic",
            ),
            section("r2", quality="720p"),
        )
        result = self.extract(page)
        self.assertEqual(th_download.STATE_READY, result.state)
        self.assertEqual(
            [
                ["https://filestore.invalid/a/Movie.1080p.part1.rar", "filestore"],
                ["https://filestore.invalid/b/Movie.1080p.part2.rar", "filestore"],
                ["https://terabytez.invalid/c/Movie.1080p.part1.rar", "terabytez"],
            ],
            result.links,
        )
        self.assertEqual(("1080p", "pw-synthetic"), (result.version, result.password))
        self.assertNotIn("promo", str(result.links))
        self.assertNotIn("premium", str(result.links))

    def test_locked_panel_waits_and_the_thanks_button_is_only_read(self):
        page = content(section("r1", gate=True), section("r2", "https://x.invalid/f"))
        result = self.extract(page)
        self.assertEqual(th_download.STATE_WAITING, result.state)
        self.assertEqual([], result.links)

    def test_release_found_by_its_name_in_the_version_key(self):
        page = content(section("r1", gate=True), section("r2", "https://f.invalid/a"))
        self.assertEqual(th_download.STATE_WAITING, self.extract(page).state)
        self.assertEqual(th_download.STATE_READY, self.extract(page, "r2").state)
        # punctuation and case do not matter, a missing extension neither
        name = name_of("r2").upper().replace(".", " ").removesuffix(" MKV")
        self.assertEqual(
            th_download.STATE_READY,
            th_download.extract_links(page, name, HOST, "1080p").state,
        )
        # too short to identify a release
        self.assertEqual(
            th_download.STATE_UNRECOGNIZED,
            th_download.extract_links(page, "r2", HOST).state,
        )

    def test_ambiguous_or_missing_panel_is_never_guessed(self):
        twice = content(
            section("r1", "https://a.invalid/f"), section("r1", "https://b.invalid/f")
        )
        self.assertEqual(th_download.STATE_UNRECOGNIZED, self.extract(twice).state)
        self.assertEqual(
            th_download.STATE_UNRECOGNIZED,
            self.extract(content(section("r2", "https://a.invalid/f"))).state,
        )

    def test_other_quality_is_refused_as_a_mismatch(self):
        panel = content(section("r1", "https://a.invalid/f", quality="720p"))
        result = self.extract(panel)
        self.assertEqual(
            (th_download.STATE_UNRECOGNIZED, True), (result.state, result.mismatch)
        )
        files = content(section("r1", "https://a.invalid/x/Movie.720p.part1.rar"))
        result = self.extract(files)
        self.assertEqual(
            (th_download.STATE_UNRECOGNIZED, True), (result.state, result.mismatch)
        )
        self.assertEqual([], result.links)
        # without an expected quality the panel's own version is the reference
        self.assertTrue(th_download.extract_links(files, name_of("r1"), HOST).mismatch)


class SearchTests(unittest.TestCase):
    def state(self, enabled):
        sections = {"Hostnames": {"th": HOST}, "TH": {"downloads_enabled": enabled}}
        return SimpleNamespace(
            values={"config": lambda n: SimpleNamespace(get=sections[n].get)}
        )

    def test_newznab_offers_confirmed_matches_only(self):
        from quasarr.search.sources import th_catalog, th_newznab

        def record(path, rid, imdb="tt0000001", match=True):
            return {
                "title": f"Synthetic.Movie.2024.1080p.{rid}",
                "imdb_id": imdb,
                "match": match,
                "size": 4 * 1024**3,
                "date": "Mon, 07 Dec 2026 10:00:00 +0000",
                "th": {"media_path": path, "release_id": rid},
            }

        records = [
            record("/catalogo/7", "r1"),
            record("/catalogo/8", "r2"),
            record("/catalogo/7", "r3", imdb="tt0000009"),
            record("/catalogo/7", "r4", match=False),
        ]
        state = self.state(True)
        state.values.update(internal_address="http://quasarr.invalid")
        with (
            patch.object(
                th_catalog, "search_catalog", return_value={"records": records}
            ),
            patch(
                "quasarr.providers.utils.Config",
                lambda n: SimpleNamespace(get=lambda k: "key"),
            ),
        ):
            found = th_newznab.Source().search(
                state, __import__("time").time(), 2000, "tt0000001"
            )
            phrase = th_newznab.Source().search(
                state, __import__("time").time(), 2000, "Synthetic"
            )
        self.assertEqual(
            ["Synthetic.Movie.2024.1080p.r1", "Synthetic.Movie.2024.1080p.r2"],
            [r["details"]["title"] for r in found],
        )
        self.assertEqual([], phrase)
        self.assertIn("/download/?payload=", found[0]["details"]["link"])
        self.assertEqual(
            {"th": th_newznab.Source},
            {k: type(v) for k, v in th_newznab.authorized_sources(state).items()},
        )
        self.assertEqual({}, th_newznab.authorized_sources(self.state(False)))


WAITING = {
    "links": [[URL, "th"]],
    "protected": True,
    "notification_details": {"reason": th_download.THANKS_NOTICE},
}


class SourceTests(unittest.TestCase):
    def setUp(self):
        self.pages = {}
        self.calls = []

        def fetch(shared_state, method, url, **kwargs):
            self.calls.append((method, url))
            status, body = self.pages.get(url, (404, ""))
            return SimpleNamespace(
                status_code=status, text=body, raise_for_status=lambda: None
            )

        patcher = patch.object(th_session, "fetch_via_requests_session", fetch)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.config = config = {
            "Hostnames": {"th": HOST},
            "TH": {"downloads_enabled": True},
        }
        self.state = SimpleNamespace(
            values={"config": lambda name: SimpleNamespace(get=config[name].get)}
        )

    def links(self):
        return th_download.Source().get_download_links(
            self.state, URL, [], "Synthetic.Movie.2024", ""
        )

    def test_ready_waiting_and_gone(self):
        page = f"https://{HOST}/catalogo/7"
        self.pages[page] = (200, content(section("r1", "https://rapidgator.invalid/f")))
        self.assertEqual(
            {
                "links": [["https://rapidgator.invalid/f", "rapidgator"]],
                "password": None,
            },
            self.links(),
        )
        self.pages[page] = (200, content(section("r1")))
        self.assertEqual(WAITING, self.links())
        self.pages[page] = (200, "<main></main>")
        self.assertEqual(WAITING, self.links())
        self.pages[page] = (404, "")
        result = self.links()
        self.assertTrue(result["terminal"])
        self.assertEqual([], result["links"])
        # only GETs of the content page, the fragment never leaves Quasarr
        self.assertEqual({("GET", page)}, set(self.calls))

    def test_disabled_downloads_read_nothing(self):
        self.config["TH"]["downloads_enabled"] = False
        result = self.links()
        self.assertTrue(result["terminal"])
        self.assertEqual([], result["links"])
        with self.assertRaises(th_download.DownloadsDisabledError):
            th_download.read_release_links(self.state, URL, name_of("r1"))
        self.assertEqual([], self.calls)


class HelperTests(unittest.TestCase):
    def test_sponsors_helper_never_gets_th_packages(self):
        from quasarr.api.sponsors_helper import select_helper_package

        th_only = (
            "Quasarr_movies_a",
            json.dumps({"title": "t", "links": [[URL, "th"]]}),
        )
        with (
            patch(
                "quasarr.api.sponsors_helper.get_download_category_from_package_id",
                return_value="movies",
            ),
            patch(
                "quasarr.api.sponsors_helper.get_download_category_mirrors",
                return_value=[],
            ),
        ):
            self.assertIsNone(select_helper_package([th_only], [HOST, "th"], ["th"]))


class EndToEndTests(unittest.TestCase):
    """One synthetic grab: wait, retry without action, manual thanks, JDownloader."""

    def setUp(self):
        from quasarr.providers import shared_state
        from quasarr.storage import config
        from quasarr.storage.categories import init_default_download_categories
        from quasarr.storage.config import Config
        from quasarr.storage.sqlite_database import DataBase

        tmp = tempfile.TemporaryDirectory()
        saved = shared_state.values, shared_state.lock
        shared_state.values = {
            "configfile": os.path.join(tmp.name, "Quasarr.ini"),
            "dbfile": os.path.join(tmp.name, "Quasarr.db"),
            "config": Config,
            "database": DataBase,
            "user_agent": "Unit/1.0",
            "external_address": "http://quasarr.invalid",
            "device": object(),
        }
        shared_state.lock = None
        config._encryption_params.clear()

        def restore():
            shared_state.values, shared_state.lock = saved
            config._encryption_params.clear()
            th_session._account_cache.clear()
            tmp.cleanup()

        self.addCleanup(restore)
        self.shared_state = shared_state
        Config("API").save("key", "unit-key")
        Config("Hostnames").save("th", HOST)
        Config("TH").save("user", mock.USER)
        Config("TH").save("password", mock.PASSWORD)
        Config("TH").save("downloads_enabled", "True")
        init_default_download_categories()

        self.site = mock.Site()
        self.thanked = False
        self.page_status = 200
        server = ThreadingHTTPServer(("127.0.0.1", 0), mock.Handler)
        server.daemon_threads = True
        server.site = self.site
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        mock.ROUTE.update(port=server.server_address[1], seen=[], fail=False)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()

        def content_page(handler, logged_in):
            if not logged_in:
                return handler._send(302, headers=[("Location", "/accedi")])
            if self.page_status != 200:
                return handler._send(self.page_status, "<html></html>")
            # the names these tests grab, as TH's version key carries them
            names = ["Synthetic.Movie.2024.1080p.WEB", "Synthetic.Show.S01E02.1080p"]
            mine = (
                section(
                    "r1",
                    "https://rapidgator.invalid/file/one",
                    "https://ddownload.invalid/f/one",
                    "/go/1",
                    names=names,
                )
                if self.thanked
                else section("r1", names=names)
            )
            other = section("r2", "https://rapidgator.invalid/file/other")
            return handler._send(200, content(mine, other))

        self.site.custom["/catalogo/7"] = content_page

        self.jd = []
        self.jd_params = []
        self.notes = []
        self.details = []
        test = self

        class Linkgrabber:
            def add_links(self, params):
                test.jd_params.extend(params)
                test.jd.append(json.loads(params[0]["links"]))
                return True

        # a stand-in for the My.JDownloader device: the real submission code
        # runs up to the API call, no JDownloader is contacted
        device = SimpleNamespace(linkgrabber=Linkgrabber())

        def run_device_request(name, fn, default=None):
            if name == "submit links to linkgrabber":
                return fn(device)
            return default

        patches = [
            patch("requests.Session", mock.RecordingSession),
            patch.object(th_session, "info"),
            patch.object(th_session, "debug"),
            patch.object(th_session, "mark_hostname_issue"),
            patch.object(th_session, "clear_hostname_issue"),
            patch.object(shared_state, "run_device_request", run_device_request),
            patch(
                "quasarr.downloads.send_tracked_notification",
                side_effect=lambda *a, **k: (
                    (
                        self.notes.append(k["case"])
                        or self.details.append(k.get("details"))
                    )
                    or {"n": 1}
                ),
            ),
            patch(
                "quasarr.downloads.update_release_notification",
                side_effect=lambda s, release, case, **k: self.notes.append(case),
            ),
            patch(
                "quasarr.api.th.downloads.update_release_notification",
                side_effect=lambda s, release, case, **k: self.notes.append(case),
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        from quasarr.api.captcha import setup_captcha_routes
        from quasarr.api.th import setup_th_routes
        from quasarr.providers.auth import add_auth_hook, audit_route_auth_modes

        self.app = Bottle()
        add_auth_hook(self.app)
        setup_th_routes(self.app, shared_state)
        setup_captcha_routes(self.app)
        audit_route_auth_modes(self.app, api_key_prefixes=("/api",))

    def call(self, method, path, json_body=None, form=None):
        environ = {}
        setup_testing_defaults(environ)
        path, _, query = path.partition("?")
        if form is not None:
            data, ctype = urlencode(form).encode(), "application/x-www-form-urlencoded"
        else:
            data = json.dumps(json_body).encode() if json_body is not None else b""
            ctype = "application/json"
        environ.update(
            REQUEST_METHOD=method,
            PATH_INFO=path,
            QUERY_STRING=query,
            CONTENT_TYPE=ctype,
            CONTENT_LENGTH=str(len(data)),
            HTTP_X_API_KEY="unit-key",
        )
        environ["wsgi.input"] = BytesIO(data)
        status, headers = [], []
        out = b"".join(
            self.app(
                environ, lambda s, h, e=None: status.append(s) or headers.extend(h)
            )
        )
        return int(status[0].split()[0]), dict(headers), out.decode("utf-8", "replace")

    def protected(self, package_id):
        raw = self.shared_state.get_db("protected").retrieve(package_id)
        return json.loads(raw) if raw else None

    def test_grab_wait_retry_thank_and_jdownloader(self):
        # 1. grab from the TH page: no links visible yet -> waiting, notified
        code, _, body = self.call(
            "POST",
            "/api/th/grab",
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "Synthetic.Movie.2024.1080p.WEB",
                "category": "movies",
                "size": 2 * 1024**3,
                "imdb_id": "tt1234567",
            },
        )
        self.assertEqual(200, code, body)
        grabbed = json.loads(body)
        self.assertEqual("waiting", grabbed["state"])
        package_id = grabbed["package_id"]
        self.assertTrue(package_id.startswith("Quasarr_movies_"))
        record = self.protected(package_id)
        self.assertEqual([[URL, "th"]], record["links"])
        self.assertEqual(2048, record["size_mb"])
        self.assertEqual(["captcha"], [str(n.value) for n in self.notes])
        self.assertEqual([], self.jd)

        # 2. the native queue sends the package to the TH action page
        code, headers, _ = self.call("GET", f"/captcha?package_id={package_id}")
        self.assertIn(code, (302, 303))
        self.assertTrue(
            headers["Location"].endswith(f"/th/manual?package_id={package_id}")
        )
        code, _, page = self.call("GET", f"/th/manual?package_id={package_id}")
        self.assertEqual(200, code)
        self.assertIn(f'href="https://{HOST}/catalogo/7"', page)
        self.assertIn("Quasarr does not thank for you", page)
        self.assertIn('action="/th/manual/retry"', page)

        # 3. retry before the user acted: still waiting, nothing sent
        code, _, page = self.call(
            "POST", "/th/manual/retry", form={"package_id": package_id}
        )
        self.assertEqual(200, code)
        self.assertIn("Still waiting", page)
        self.assertIsNotNone(self.protected(package_id))
        self.assertEqual([], self.jd)

        # 4. the user thanks the release on TH in the browser (outside Quasarr)
        self.thanked = True

        # 5. retry: only this release's external links go to JDownloader
        code, _, page = self.call(
            "POST", "/th/manual/retry", form={"package_id": package_id}
        )
        self.assertEqual(200, code)
        self.assertIn("Sent 2 links to JDownloader", page)
        self.assertEqual(
            [
                [
                    "https://rapidgator.invalid/file/one",
                    "https://ddownload.invalid/f/one",
                ]
            ],
            self.jd,
        )
        # what the native submission hands to JDownloader's link grabber
        params = self.jd_params[0]
        self.assertEqual(
            (
                False,
                "Synthetic.Movie.2024.1080p.WEB",
                package_id,
                "Quasarr/<jd:packagename>",
            ),
            (
                params["autostart"],
                params["packageName"],
                params["comment"],
                params["destinationFolder"],
            ),
        )
        self.assertIsNone(self.protected(package_id))
        self.assertEqual(["captcha", "solved"], [str(n.value) for n in self.notes])

        # 6. a later retry finds nothing to do
        code, _, page = self.call(
            "POST", "/th/manual/retry", form={"package_id": package_id}
        )
        self.assertIn("not found or already handled", page)

        # Quasarr only logged in and read pages: no thanks, no other POST
        posts = [p for m, p in self.site.requests if m == "POST"]
        self.assertEqual(["/accedi"], [urlsplit(p).path for p in posts])
        paths = {urlsplit(p).path for m, p in self.site.requests if m == "GET"}
        self.assertEqual({"/", "/catalogo/7"}, paths)
        self.assertNotIn("/go/1", {s[3] for s in mock.ROUTE["seen"]})

    def grab_waiting(self):
        code, _, body = self.call(
            "POST",
            "/api/th/grab",
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "Synthetic.Movie.2024.1080p.WEB",
                "category": "movies",
            },
        )
        self.assertEqual(200, code, body)
        grabbed = json.loads(body)
        self.assertEqual("waiting", grabbed["state"])
        return grabbed["package_id"]

    def page_reads(self):
        return sum(1 for m, p in self.site.requests if m == "GET" and "/catalogo/" in p)

    def test_watcher_sends_the_links_once_the_user_thanked(self):
        from quasarr.api.th.downloads import WATCH_DELAYS, Watcher

        package_id = self.grab_waiting()
        # the waiting notification explains the manual thanks
        self.assertEqual([{"reason": th_download.THANKS_NOTICE}], self.details)
        watcher, reads = Watcher(self.shared_state), self.page_reads()

        self.assertIsNone(watcher.tick(now=0))  # first read only after a pause
        self.assertIsNone(watcher.tick(now=WATCH_DELAYS[0] - 1))
        self.assertEqual(reads, self.page_reads())
        self.assertEqual((package_id, "waiting"), watcher.tick(now=WATCH_DELAYS[0]))
        self.assertEqual(reads + 1, self.page_reads())
        # the pause grows while nobody thanked
        next_read = WATCH_DELAYS[0] + WATCH_DELAYS[1]
        self.assertIsNone(watcher.tick(now=next_read - 1))

        # a duplicate grab (Radarr again) neither sends nor queues anything new
        self.thanked = True
        self.assertEqual(package_id, self.grab_waiting_or_existing())
        self.assertEqual([], self.jd)

        self.assertEqual((package_id, "sent"), watcher.tick(now=next_read))
        self.assertEqual(1, len(self.jd))
        self.assertIsNone(self.protected(package_id))
        self.assertEqual(["captcha", "solved"], [str(n.value) for n in self.notes])
        # nothing left to read, and no POST besides the login
        reads = self.page_reads()
        self.assertIsNone(watcher.tick(now=next_read + 10**6))
        self.assertEqual(reads, self.page_reads())
        posts = [p for m, p in self.site.requests if m == "POST"]
        self.assertEqual(["/accedi"], [urlsplit(p).path for p in posts])

    def grab_waiting_or_existing(self):
        code, _, body = self.call(
            "POST",
            "/api/th/grab",
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "Synthetic.Movie.2024.1080p.WEB",
                "category": "movies",
            },
        )
        self.assertEqual(200, code, body)
        return json.loads(body)["package_id"]

    def test_watcher_backs_off_after_errors_and_stops_on_gone_pages(self):
        from quasarr.api.th.downloads import (
            WATCH_DELAYS,
            WATCH_ERROR_PAUSE_SECONDS,
            Watcher,
        )

        package_id = self.grab_waiting()
        watcher = Watcher(self.shared_state)
        watcher.tick(now=0)
        mock.ROUTE["fail"] = True
        self.assertEqual((package_id, "error"), watcher.tick(now=WATCH_DELAYS[0]))
        mock.ROUTE["fail"] = False
        reads = self.page_reads()
        # TH is left alone during the pause, then read again
        later = WATCH_DELAYS[0] + WATCH_ERROR_PAUSE_SECONDS
        self.assertIsNone(watcher.tick(now=later - 1))
        self.assertEqual(reads, self.page_reads())
        self.assertIsNotNone(self.protected(package_id))

        # the page is gone: the package fails, nothing is sent or read again
        self.page_status = 404
        self.assertEqual((package_id, "gone"), watcher.tick(now=later))
        self.assertIsNone(self.protected(package_id))
        self.assertIsNotNone(self.shared_state.get_db("failed").retrieve(package_id))
        self.assertEqual(["captcha", "failed"], [str(n.value) for n in self.notes])
        reads = self.page_reads()
        self.assertIsNone(watcher.tick(now=later + 10**6))
        self.assertEqual(reads, self.page_reads())
        self.assertEqual([], self.jd)

    def test_watcher_reads_nothing_while_downloads_are_off(self):
        from quasarr.api.th.downloads import Watcher
        from quasarr.storage.config import Config

        self.grab_waiting()
        Config("TH").save("downloads_enabled", "False")
        reads = self.page_reads()
        watcher = Watcher(self.shared_state)
        self.assertIsNone(watcher.tick(now=0))
        self.assertIsNone(watcher.tick(now=10**6))
        self.assertEqual(reads, self.page_reads())

    def test_grab_with_visible_links_goes_straight_to_jdownloader(self):
        self.thanked = True
        code, _, body = self.call(
            "POST",
            "/api/th/grab",
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "Synthetic.Show.S01E02.1080p",
                "category": "shows",
            },
        )
        self.assertEqual(200, code, body)
        result = json.loads(body)
        self.assertEqual("sent", result["state"])
        self.assertTrue(result["package_id"].startswith("Quasarr_tv_"))
        self.assertEqual(1, len(self.jd))
        self.assertIsNone(self.protected(result["package_id"]))

    def test_disabled_by_default(self):
        from quasarr.storage.config import Config

        Config("TH").delete("downloads_enabled")
        self.assertIs(False, Config("TH").get("downloads_enabled"))
        code, _, body = self.call(
            "POST",
            "/api/th/grab",
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "t",
                "category": "movies",
            },
        )
        self.assertEqual(403, code)
        self.assertIn("disabled", body)
        # a package left waiting from before is not read either
        self.shared_state.get_db("protected").update_store(
            "Quasarr_movies_x", json.dumps({"title": "t", "links": [[URL, "th"]]})
        )
        code, _, page = self.call(
            "POST", "/th/manual/retry", form={"package_id": "Quasarr_movies_x"}
        )
        self.assertIn("TH downloads are disabled", page)
        self.assertEqual([], self.site.requests)
        self.assertEqual([], self.jd)

    def test_bad_grabs_are_refused(self):
        for body in (
            {
                "release_id": "r1",
                "media_path": "/download/7",
                "title": "t",
                "category": "movies",
            },
            {
                "release_id": "r 1",
                "media_path": "/catalogo/7",
                "title": "t",
                "category": "movies",
            },
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "",
                "category": "movies",
            },
            {
                "release_id": "r1",
                "media_path": "/catalogo/7",
                "title": "t",
                "category": "music",
            },
        ):
            with self.subTest(body):
                code, _, _ = self.call("POST", "/api/th/grab", body)
                self.assertEqual(400, code)
        self.assertEqual([], self.site.requests)


if __name__ == "__main__":
    unittest.main()
