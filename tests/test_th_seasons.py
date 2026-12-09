# -*- coding: utf-8 -*-
"""TH season metadata from a content page: synthetic pages shaped like the
sanitized live capture, no network."""

import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_catalog, th_seasons

GIB = 1024 * 1024 * 1024


def season_bar(active, count, others=(1, 2, 3)):
    buttons = "".join(
        f"<button class='vx4-season'>Stagione {n}</button>" for n in others
    )
    small = f"<small class='vx4-season__count'>{count}</small>" if count else ""
    buttons += f"<button class='vx4-season active'>Stagione {active} {small}</button>"
    return (
        "<div class='vx5-seasonbar vx5-seasonbar--top'>"
        f"<div class='vx4-seasons'>{buttons}</div></div>"
    )


def episode_heading(text):
    return (
        "<div class='rel-episodes'><section class='rel-episode'>"
        f"<h3>{text}</h3></section></div>"
    )


def version(title, size_text):
    return (
        "<section class='vm'><header class='vm-head'>"
        f"<h3>{title}</h3><span class='vm-size'>{size_text}</span></header>"
        "<div class='vm-tile'><div><span>640 kb/s</span></div></div>"
        "<details class='vm-report'><summary><span><strong>Report tecnico completo"
        "</strong></span></summary><div class='vm-report__body'><pre>x</pre></div>"
        "</details></section>"
    )


def progress(live, count):
    return (
        "<article class='rel-panel vx5-panel'><div class='vx5-box vx5-select'>"
        "<h3 class='vx5-shelf__title'>Synthetic Show Stagione 4</h3></div></article>"
        "<div class='vx5-box vx5-hosts'><div class='vx4-progress'>"
        f"<span class='vx4-progress__live'>{live}</span>"
        f"<span class='vx4-progress__count'>{count}</span></div>"
        "<a class='ph-host' href='https://hoster.invalid/file/secret'>Host</a></div>"
    )


def page(*parts, meta="2024 – In corso"):
    return (
        "<html><body><div class='dt-info'><div class='dt-meta'>"
        f"<a class='dt-meta__item' href='/x'>{meta}</a>"
        "<span class='dt-meta__item'>4 stagioni · 38 episodi</span></div></div>"
        f"<main>{''.join(parts)}</main></body></html>"
    )


SYNTHETIC = page(
    season_bar(4, "8 / 10"),
    episode_heading("Stagione 4 · Episodi disponibili (8 di 10)"),
    version("Synthetic Show Stagione 4 (1080p)", "1,4 GB per episodio"),
    version("Synthetic Show Stagione 4 (2160p)", "3,1 GB per episodio"),
    version("Synthetic Show Stagione 3 (720p)", "700 MB per episodio"),
    progress("In corso", "8 di 10 episodi"),
)


class ParseTests(unittest.TestCase):
    def test_seasons_counts_and_availability(self):
        details = th_seasons.parse_season_details(SYNTHETIC)
        seasons = {s["season"]: s for s in details["seasons"]}
        self.assertEqual([1, 2, 3, 4], list(seasons))
        self.assertEqual(
            (8, 10, "in_progress", ["season_bar", "episode_list"]),
            (
                seasons[4]["published"],
                seasons[4]["total"],
                seasons[4]["availability"],
                seasons[4]["sources"],
            ),
        )
        for n in (1, 2, 3):
            # a season without a stated count stays unverified
            self.assertEqual("unverified", seasons[n]["availability"])
            self.assertIsNone(seasons[n]["total"])
        self.assertTrue(details["series_in_progress"])

    def test_versions_belong_to_the_season_their_header_names(self):
        versions = th_seasons.parse_season_details(SYNTHETIC)["versions"]
        self.assertEqual(
            [
                (4, "1080p", int(1.4 * 1024) * 1024 * 1024),
                (4, "2160p", int(3.1 * 1024) * 1024 * 1024),
                (3, "720p", 700 * 1024 * 1024),
            ],
            [(v["season"], v["resolution"], v["episode_size"]) for v in versions],
        )

    def test_per_episode_size_is_never_a_season_total(self):
        details = th_seasons.parse_season_details(SYNTHETIC)
        sizes = {v["episode_size"] for v in details["versions"]}
        # 8 published episodes of 1.4 GiB would be over 11 GiB: never computed
        self.assertTrue(all(s < 4 * GIB for s in sizes))
        self.assertNotIn("size", details["seasons"][0])
        # a size not stated per episode is not taken as one
        other = th_seasons.parse_season_details(
            page(version("Show Stagione 4 (1080p)", "11,2 GB"))
        )
        self.assertIsNone(other["versions"][0]["episode_size"])

    def test_progress_blocks_get_no_season(self):
        details = th_seasons.parse_season_details(SYNTHETIC)
        self.assertEqual(
            [
                {
                    "in_progress_label": True,
                    "published": 8,
                    "total": 10,
                    "season": None,
                    "repeats": 1,
                    "matches_stated_count": True,
                }
            ],
            details["progress"],
        )

    def test_no_links_and_no_complete_from_report_summaries(self):
        details = th_seasons.parse_season_details(SYNTHETIC)
        dumped = json.dumps(details)
        self.assertNotIn("hoster.invalid", dumped)
        self.assertNotIn("http", dumped)
        self.assertNotIn("complete", {s["availability"] for s in details["seasons"]})

    def test_complete_season(self):
        details = th_seasons.parse_season_details(
            page(
                season_bar(4, "10 / 10"),
                episode_heading("Stagione 4 · Episodi (10 di 10)"),
                meta="2024 – 2025",
            )
        )
        season = details["seasons"][-1]
        self.assertEqual(
            (10, 10, "complete"),
            (season["published"], season["total"], season["availability"]),
        )
        self.assertFalse(details["series_in_progress"])

    def test_conflicting_or_malformed_counts_stay_unverified(self):
        for parts in (
            (season_bar(4, "8 / 10"), episode_heading("Stagione 4 (9 di 10)")),
            (season_bar(4, "11 / 10"),),
            (season_bar(4, "8 / 0"),),
            (season_bar(4, "otto / dieci"),),
            (season_bar(4, None),),
        ):
            with self.subTest(parts):
                season = th_seasons.parse_season_details(page(*parts))["seasons"][-1]
                self.assertEqual(4, season["season"])
                self.assertEqual("unverified", season["availability"])
                self.assertIsNone(season["published"])

    def test_headers_naming_several_seasons_are_not_assigned(self):
        details = th_seasons.parse_season_details(
            page(version("Show Stagione 3 e Stagione 4 (1080p)", "1 GB per episodio"))
        )
        self.assertIsNone(details["versions"][0]["season"])

    def test_page_without_season_markup(self):
        details = th_seasons.parse_season_details("<main><p>Synthetic</p></main>")
        self.assertEqual(
            {
                "seasons": [],
                "versions": [],
                "progress": [],
                "version_panels": [],
                "series_in_progress": False,
                "notes": [],
            },
            details,
        )


class ConsolidationTests(unittest.TestCase):
    def test_repeated_progress_blocks_count_once_and_match_the_stated_count(self):
        html = page(
            season_bar(4, "8 / 10"),
            progress("In corso", "8 di 10 episodi"),
            progress("In corso", "8 di 10 episodi"),
            progress("In corso", "8 di 10 episodi"),
            progress("In corso", "3 di 6 episodi"),
        )
        found = th_seasons.parse_season_details(html)["progress"]
        self.assertEqual(
            [(8, 10, 3, True), (3, 6, 1, False)],
            [
                (p["published"], p["total"], p["repeats"], p["matches_stated_count"])
                for p in found
            ],
        )
        self.assertEqual({None}, {p["season"] for p in found})

    def test_season_count_never_confirms_single_episodes(self):
        details = th_seasons.parse_season_details(SYNTHETIC)
        self.assertEqual(
            {"unconfirmed"}, {s["episode_availability"] for s in details["seasons"]}
        )
        self.assertTrue(all("episodes" not in s for s in details["seasons"]))

    def test_consistency_notes(self):
        details = th_seasons.parse_season_details(
            page(
                season_bar(4, "8 / 10", others=()),
                episode_heading("Stagione 4 (9 di 10)"),
                version("Show Stagione 7 (1080p)", "1 GB per episodio"),
                version("Show Stagione 4 (720p)", "4 GB"),
            )
        )
        self.assertEqual(
            [
                "Season 4: the page states different episode counts",
                "A version names season 7, which the season bar lacks",
                "Show Stagione 4 (720p): no size stated per episode",
            ],
            details["notes"],
        )
        self.assertEqual([], th_seasons.parse_season_details(SYNTHETIC)["notes"])


class DecodingTests(unittest.TestCase):
    def response(self, body, content_type="text/html"):
        import requests

        r = requests.Response()
        r._content = body
        r.headers["Content-Type"] = content_type
        r.encoding = requests.utils.get_encoding_from_headers(r.headers)
        return r

    def test_utf8_page_without_charset_is_not_garbled(self):
        from quasarr.search.sources.th_metadata import response_html

        body = "<h3>MediaInfo · Stagione 4 – più</h3>".encode("utf-8")
        r = self.response(body)
        self.assertNotEqual("<h3>MediaInfo · Stagione 4 – più</h3>", r.text)
        self.assertEqual("<h3>MediaInfo · Stagione 4 – più</h3>", response_html(r))

    def test_declared_charsets_win(self):
        from quasarr.search.sources.th_metadata import response_html

        latin = "<meta charset='iso-8859-1'><p>più</p>".encode("latin-1")
        self.assertEqual(
            "<meta charset='iso-8859-1'><p>più</p>", response_html(self.response(latin))
        )
        header = "<p>più</p>".encode("latin-1")
        self.assertEqual(
            "<p>più</p>",
            response_html(self.response(header, "text/html; charset=ISO-8859-1")),
        )
        broken = b"<p>\xff\xfe</p>"
        self.assertEqual(
            self.response(broken).text, response_html(self.response(broken))
        )

    def test_detail_page_text_is_decoded_before_parsing(self):
        body = SYNTHETIC.replace(
            "Synthetic Show Stagione 4 (1080p)", "Synthetic · Stagione 4 (1080p) – più"
        ).encode("utf-8")
        details = th_seasons.parse_season_details(
            __import__(
                "quasarr.search.sources.th_metadata", fromlist=["x"]
            ).response_html(self.response(body))
        )
        self.assertEqual(
            "Synthetic · Stagione 4 (1080p) – più", details["versions"][0]["title"]
        )


class Table:
    def __init__(self):
        self.data = {}

    def retrieve(self, key):
        return self.data.get(key)

    def update_store(self, key, value):
        self.data[key] = value


class DetailsTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        tables = {}
        sections = {
            "Hostnames": {"th": "th.invalid"},
            "TH": {"movies_kind": "mk", "shows_kind": "sk"},
        }
        self.state = SimpleNamespace(
            values={
                "config": lambda n: SimpleNamespace(get=sections.get(n, {}).get),
                "database": lambda n: tables.setdefault(n, Table()),
            }
        )
        body = SYNTHETIC.replace(
            "</main>", "<a href='https://www.imdb.com/title/tt1234567/'>IMDb</a></main>"
        )

        def fetch(shared_state, method, url, **kwargs):
            self.calls.append((method, url))
            return SimpleNamespace(text=body, status_code=200)

        patcher = patch.object(th_session, "fetch_via_requests_session", fetch)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_read_once_and_imdb_kept(self):
        first = th_seasons.season_details(self.state, "/catalogo/7")
        second = th_seasons.season_details(self.state, "/catalogo/7")
        self.assertEqual([("GET", "https://th.invalid/catalogo/7")], self.calls)
        self.assertEqual(first["seasons"], second["seasons"])
        self.assertEqual(
            (True, "tt1234567"), th_catalog.cached_imdb_id(self.state, "/catalogo/7")
        )

    def test_only_content_pages(self):
        for path in ("/download/7", "https://other.invalid/catalogo/7", None):
            with self.subTest(path), self.assertRaises(th_catalog.CatalogError):
                th_seasons.season_details(self.state, path)
        self.assertEqual([], self.calls)


if __name__ == "__main__":
    unittest.main()
