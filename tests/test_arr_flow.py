# -*- coding: utf-8 -*-
"""Native Newznab/SABnzbd flow as Radarr and Sonarr use it, end to end.

The real /api routes, search fan-out, release filter, payload links, download
dispatch and JDownloader submission run unchanged. Only the edges are
synthetic: one controlled search/download source on a .invalid host, the *arr
clients, IMDb metadata and the My.JDownloader device. No network.
"""

import json
import os
import tempfile
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit
from wsgiref.util import setup_testing_defaults
from xml.etree import ElementTree

from bottle import Bottle

from quasarr.constants import SEARCH_CAT_MOVIES, SEARCH_CAT_SHOWS
from quasarr.providers.utils import generate_download_link, is_valid_release

HOST = "zz.invalid"
RADARR = "Radarr/6.0.4.10291"
SONARR = "Sonarr/4.0.15.2941"
MOVIE_IMDB = "tt0000001"
SHOW_IMDB = "tt0000002"

CATALOG = [
    # (title, imdb, size_mb)
    ("Synthetic.Movie.2024.1080p.WEB.h264-GRP", MOVIE_IMDB, 4096),
    ("Synthetic.Movie.2024.2160p.WEB.h265-GRP", MOVIE_IMDB, 12288),
    ("Synthetic.Show.S04E01.1080p.WEB.h264-GRP", SHOW_IMDB, 1400),
    ("Synthetic.Show.S04E02.1080p.WEB.h264-GRP", SHOW_IMDB, 1400),
    ("Synthetic.Show.S04.1080p.WEB.h264-GRP", SHOW_IMDB, 11200),
    ("Synthetic.Show.S03E01.720p.WEB.h264-GRP", SHOW_IMDB, 700),
]


class ControlledSearchSource:
    """A source whose site is a fixed list: the native filter still decides."""

    initials = "zz"
    language = "en"
    supports_imdb = True
    supports_phrase = False
    supports_absolute_numbering = False
    supports_date_numbering = False
    supported_categories = [SEARCH_CAT_MOVIES, SEARCH_CAT_SHOWS]
    requires_login = requires_account = invite_only = False
    requires_flaresolverr = requires_radarr = False
    custom_hostname = HOST

    def __init__(self):
        self.searches = []

    def search(
        self,
        shared_state,
        start_time,
        search_category,
        search_string="",
        season=None,
        episode=None,
        **kwargs,
    ):
        self.searches.append((search_category, search_string, season, episode))
        releases = []
        for n, (title, imdb, size_mb) in enumerate(CATALOG):
            if imdb != search_string:
                continue
            if not is_valid_release(
                title, search_category, search_string, season, episode
            ):
                continue
            url = f"https://{HOST}/release/{n}"
            releases.append(
                {
                    "details": {
                        "title": title,
                        "hostname": self.initials,
                        "imdb_id": imdb,
                        "link": generate_download_link(
                            shared_state, title, url, size_mb, "", imdb, "zz"
                        ),
                        "size": size_mb * 1024 * 1024,
                        "date": "Mon, 07 Dec 2026 10:00:00 +0000",
                        "source": url,
                    },
                    "type": "protected",
                }
            )
        return releases

    def feed(self, *args, **kwargs):
        return []


class ControlledDownloadSource:
    initials = "zz"
    custom_hostname = HOST

    def get_download_links(self, shared_state, url, mirrors, title, password):
        n = url.rsplit("/", 1)[-1]
        return {
            "links": [
                [f"https://rapidgator.invalid/file/{n}", "rapidgator"],
                [f"https://ddownload.invalid/f/{n}", "ddownload"],
            ]
        }


class ArrFlowTests(unittest.TestCase):
    def setUp(self):
        from quasarr.providers import shared_state
        from quasarr.search import search_cache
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
            "internal_address": "http://quasarr.invalid",
            "external_address": "http://quasarr.invalid",
            "device": object(),
            "radarr_client": object(),
            "sonarr_client": object(),
        }
        shared_state.lock = None
        config._encryption_params.clear()
        search_cache.cache.clear()

        def restore():
            shared_state.values, shared_state.lock = saved
            config._encryption_params.clear()
            search_cache.cache.clear()
            tmp.cleanup()

        self.addCleanup(restore)
        self.shared_state = shared_state
        Config("API").save("key", "unit-key")
        init_default_download_categories()

        self.source = ControlledSearchSource()
        self.jd = []
        test = self

        class Linkgrabber:
            def add_links(self, params):
                test.jd.extend(params)
                return True

        device = SimpleNamespace(linkgrabber=Linkgrabber())

        def run_device_request(name, fn, default=None):
            return fn(device) if name == "submit links to linkgrabber" else default

        patches = [
            patch("quasarr.search.get_sources", lambda: {"zz": self.source}),
            patch("quasarr.api.arr.get_sources", lambda: {"zz": self.source}),
            patch(
                "quasarr.downloads.get_download_sources",
                lambda: {"zz": ControlledDownloadSource()},
            ),
            patch("quasarr.search.get_imdb_metadata", lambda *a, **k: None),
            patch.object(shared_state, "run_device_request", run_device_request),
            patch("quasarr.downloads.send_tracked_notification", lambda *a, **k: {}),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

        from quasarr.api.arr import setup_arr_routes
        from quasarr.providers.auth import add_auth_hook

        self.app = Bottle()
        add_auth_hook(self.app)
        setup_arr_routes(self.app)

    def call(self, client, method, path, query, body=b"", ctype=""):
        environ = {}
        setup_testing_defaults(environ)
        environ.update(
            REQUEST_METHOD=method,
            PATH_INFO=path,
            QUERY_STRING=urlencode(query),
            CONTENT_TYPE=ctype,
            CONTENT_LENGTH=str(len(body)),
            HTTP_USER_AGENT=client,
        )
        environ["wsgi.input"] = BytesIO(body)
        status = []
        out = b"".join(self.app(environ, lambda s, h, e=None: status.append(s)))
        return int(status[0].split()[0]), out.decode("utf-8")

    def newznab(self, client, **query):
        code, body = self.call(client, "GET", "/api", {"apikey": "unit-key", **query})
        self.assertEqual(200, code)
        items = ElementTree.fromstring(body.strip()).findall(".//item")
        return [
            (
                item.findtext("title"),
                item.find("enclosure").get("url"),
                int(item.find("enclosure").get("length")),
            )
            for item in items
        ]

    def sab(self, client, **query):
        code, body = self.call(client, "GET", "/api", {"apikey": "unit-key", **query})
        self.assertEqual(200, code)
        return json.loads(body)

    def test_caps_announce_imdb_season_and_episode_and_both_categories(self):
        _, body = self.call(RADARR, "GET", "/api", {"apikey": "unit-key", "t": "caps"})
        caps = ElementTree.fromstring(body.strip())
        self.assertEqual(
            "imdbid,season,ep",
            caps.find(".//tv-search").get("supportedParams"),
        )
        self.assertEqual("imdbid", caps.find(".//movie-search").get("supportedParams"))
        ids = {c.get("id") for c in caps.iter("category")}
        self.assertTrue({str(SEARCH_CAT_MOVIES), str(SEARCH_CAT_SHOWS)} <= ids)

    def test_api_key_is_required(self):
        code, _ = self.call(RADARR, "GET", "/api", {"t": "movie", "imdbid": "1"})
        self.assertIn(code, (401, 403))

    def test_radarr_imdb_search_only_returns_the_movie(self):
        items = self.newznab(
            RADARR, t="movie", imdbid=MOVIE_IMDB[2:], cat=str(SEARCH_CAT_MOVIES)
        )
        self.assertEqual(
            {
                "[ZZ] Synthetic.Movie.2024.1080p.WEB.h264-GRP",
                "[ZZ] Synthetic.Movie.2024.2160p.WEB.h265-GRP",
            },
            {title for title, _, _ in items},
        )
        self.assertIn(4096 * 1024 * 1024, {length for _, _, length in items})

    def test_sonarr_season_and_episode_searches(self):
        season = self.newznab(
            SONARR,
            t="tvsearch",
            imdbid=SHOW_IMDB,
            season="4",
            cat=str(SEARCH_CAT_SHOWS),
        )
        episode = self.newznab(
            SONARR,
            t="tvsearch",
            imdbid=SHOW_IMDB,
            season="4",
            ep="1",
            cat=str(SEARCH_CAT_SHOWS),
        )
        season_titles = {t for t, _, _ in season}
        episode_titles = {t for t, _, _ in episode}
        self.assertIn("[ZZ] Synthetic.Show.S04.1080p.WEB.h264-GRP", season_titles)
        self.assertNotIn("[ZZ] Synthetic.Show.S03E01.720p.WEB.h264-GRP", season_titles)
        self.assertEqual(
            {"[ZZ] Synthetic.Show.S04E01.1080p.WEB.h264-GRP"}, episode_titles
        )
        self.assertIn((SEARCH_CAT_SHOWS, SHOW_IMDB, "4", "1"), self.source.searches)

    def test_phrase_search_without_imdb_is_not_run_for_sonarr(self):
        self.newznab(
            SONARR, t="tvsearch", q="Synthetic Show", cat=str(SEARCH_CAT_SHOWS)
        )
        self.assertEqual([], self.source.searches)

    def grab(self, client, item, cat, via):
        """Hand a found release to Quasarr's SABnzbd API as the *arr does."""
        link = item[1]
        split = urlsplit(link)
        query = {k: v[0] for k, v in parse_qs(split.query).items()}
        code, nzb = self.call(client, "GET", split.path, query)
        self.assertEqual(200, code)
        if via == "addurl":
            return self.sab(client, mode="addurl", name=link, cat=cat)
        boundary = "unitboundary"
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="name"; '
            f'filename="x.nzb"\r\nContent-Type: application/x-nzb\r\n\r\n'
            f"{nzb}\r\n--{boundary}--\r\n"
        ).encode()
        code, out = self.call(
            client,
            "POST",
            "/api",
            {"apikey": "unit-key", "mode": "addfile", "cat": cat},
            body,
            f"multipart/form-data; boundary={boundary}",
        )
        self.assertEqual(200, code)
        return json.loads(out)

    def test_radarr_grab_reaches_jdownloader(self):
        item = self.newznab(RADARR, t="movie", imdbid=MOVIE_IMDB)[0]
        result = self.grab(RADARR, item, "movies", "addfile")
        self.assertTrue(result["status"])
        self.assertEqual(1, len(result["nzo_ids"]))
        self.assertEqual(1, len(self.jd))
        sent = self.jd[0]
        self.assertEqual(item[0].removeprefix("[ZZ] "), sent["packageName"])
        self.assertEqual(result["nzo_ids"][0], sent["comment"])
        self.assertFalse(sent["autostart"])
        links = json.loads(sent["links"])
        self.assertTrue(links)
        self.assertTrue(all(".invalid/" in link for link in links))

    def test_sonarr_grab_by_addurl_reaches_jdownloader(self):
        item = self.newznab(SONARR, t="tvsearch", imdbid=SHOW_IMDB, season="4", ep="1")[
            0
        ]
        result = self.sab(SONARR, mode="addurl", name=item[1], cat="tv")
        self.assertTrue(result["status"])
        self.assertEqual(1, len(self.jd))
        self.assertEqual(
            "Synthetic.Show.S04E01.1080p.WEB.h264-GRP", self.jd[0]["packageName"]
        )
        self.assertEqual(result["nzo_ids"][0], self.jd[0]["comment"])

    def test_sab_client_handshake(self):
        self.assertEqual({"auth": "apikey"}, self.sab(SONARR, mode="auth"))
        self.assertIn("Quasarr", self.sab(SONARR, mode="version")["version"])
        cats = self.sab(RADARR, mode="get_cats")["categories"]
        self.assertTrue({"*", "movies", "tv"} <= set(cats))


if __name__ == "__main__":
    unittest.main()
