# -*- coding: utf-8 -*-
"""TH metadata catalog and page: synthetic pages only, no network."""

import json
import os
import tempfile
import time
import unittest
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from wsgiref.util import setup_testing_defaults

from bottle import Bottle

from quasarr.constants import SEARCH_CAT_MOVIES
from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_catalog, th_listing, th_metadata

HOST = "th.invalid"


def row(release_id, name, media="/catalogo/1"):
    meta = f"<span class='rl-row__meta'><a href='{media}'>Synthetic</a></span>"
    return (
        f"<li class='rl-row' data-release-id='{release_id}' data-media-id='1'>"
        f"<span class='rl-row__name' title='{name}'>{name}</span>{meta}"
        "<time datetime='2026-01-02T03:04:05Z'></time>"
        "<span class='rl-cell--size'>1 GiB</span></li>"
    )


def page(*rows, current=None, total=None):
    nav = (
        f"<nav class='rl__pages' aria-label='Pagina {current} di {total}'></nav>"
        if current
        else ""
    )
    return f"<main><ol class='rl__list'>{''.join(rows)}</ol>{nav}</main>"


def content_page(*imdb_hrefs):
    links = "".join(f"<a href='{href}'>IMDb</a>" for href in imdb_hrefs)
    return f"<main><h1>Synthetic</h1>{links}</main>"


class Section:
    def __init__(self, data):
        self.data = dict(data)

    def get(self, key):
        return self.data.get(key)


class Table:
    def __init__(self):
        self.data = {}

    def retrieve(self, key):
        return self.data.get(key)

    def update_store(self, key, value):
        self.data[key] = value

    def delete(self, key):
        self.data.pop(key, None)


def make_state(movies_kind="mk", shows_kind="sk", path=None, host=HOST):
    th = {"movies_kind": movies_kind, "shows_kind": shows_kind}
    if path is not None:
        th["releases_path"] = path
    sections = {"Hostnames": Section({"th": host}), "TH": Section(th)}
    tables = {}

    def database(name):
        return tables.setdefault(name, Table())

    return SimpleNamespace(
        values={
            "config": lambda name: sections.get(name, Section({})),
            "database": database,
        }
    )


class FakeSite:
    """Answers TH URLs with synthetic pages and records what was asked."""

    def __init__(self):
        self.pages = {}
        self.urls = []

    def fetch(self, shared_state, method, url, **kwargs):
        self.urls.append(url)
        parts = urlsplit(url)
        key = (
            parts.path,
            tuple(sorted((k, tuple(v)) for k, v in parse_qs(parts.query).items())),
        )
        body = self.pages.get(key, self.pages.get(parts.path, ""))
        return SimpleNamespace(text=body, status_code=200)


def key(path, **params):
    return (path, tuple(sorted((k, (v,)) for k, v in params.items())))


class CatalogCase(unittest.TestCase):
    def setUp(self):
        self.site = FakeSite()
        patcher = patch.object(
            th_session, "fetch_via_requests_session", side_effect=self.site.fetch
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.state = make_state()


class AddressTests(unittest.TestCase):
    def test_list_url_follows_the_observed_shape(self):
        self.assertEqual(
            "https://th.invalid/releases", th_catalog.list_url(HOST, "/releases")
        )
        self.assertEqual(
            "https://th.invalid/releases?kind=mk&page=3",
            th_catalog.list_url(HOST, "/releases", kind="mk", page=3),
        )
        self.assertEqual(
            "https://th.invalid/releases?kind=sk&q=Nome+%C3%A8+Titolo&page=2",
            th_catalog.list_url(
                HOST, "/releases", kind="sk", query="Nome è Titolo", page=2
            ),
        )

    def test_settings_validate_runtime_values(self):
        settings = th_catalog.catalog_settings(make_state())
        self.assertEqual(
            {
                "host": HOST,
                "path": "/releases",
                "kinds": {"movies": "mk", "shows": "sk"},
            },
            settings,
        )
        for state in (
            make_state(host=""),
            make_state(host="https://th.invalid/x"),
            make_state(path="//other.invalid"),
            make_state(path="/releases?x=1"),
            make_state(movies_kind="a b"),
            make_state(shows_kind="x&page=9"),
        ):
            with self.subTest(state), self.assertRaises(th_catalog.CatalogError):
                th_catalog.catalog_settings(state)
        self.assertEqual(
            {"movies": None, "shows": None},
            th_catalog.catalog_settings(make_state("", ""))["kinds"],
        )

    def test_media_path_accepts_only_content_pages(self):
        parse = th_metadata.parse_media_path
        self.assertEqual("/catalogo/12", parse("/catalogo/12"))
        self.assertEqual("/catalogo/12", parse("https://th.invalid/catalogo/12"))
        for href in (
            None,
            "",
            "/catalogo/abc",
            "/catalogo/12?x=1",
            "/catalogo/12#top",
            "/download/12",
            "http://th.invalid/catalogo/12",
            "https://[bad/catalogo/1",
        ):
            with self.subTest(href):
                self.assertIsNone(parse(href))

    def test_rows_carry_their_media_path(self):
        parsed = th_metadata.parse_release_page(page(row("r1", "Synthetic.Movie.2024")))
        self.assertEqual("/catalogo/1", parsed.releases[0].media_path)
        record = th_listing.to_record(parsed.releases[0])
        self.assertEqual("/catalogo/1", record["th"]["media_path"])


class NormalizationTests(unittest.TestCase):
    def title(self, name, season=None, episode=None):
        kind, seasons, episodes = th_metadata.classify(name)
        return th_catalog.matching_title(name, kind, seasons, episodes, season, episode)

    def test_italian_numbering_becomes_quasarr_tags(self):
        for name, expected in (
            ("Synthetic.Show.1x02.720p.WEB", "Synthetic.Show.S01E02.720p.WEB"),
            ("Synthetic.Show.Stagione.2.1080p", "Synthetic.Show.S02.1080p"),
            ("Synthetic Show Stagione 3 1080p", "Synthetic Show S03 1080p"),
            ("Synthetic.Show.S01E02E03.1080p", "Synthetic.Show.S01E02-E03.1080p"),
            ("Synthetic.Show.1x02-04.720p", "Synthetic.Show.S01E02-E04.720p"),
            ("Synthetic.Show.S01E02.1080p", "Synthetic.Show.S01E02.1080p"),
        ):
            with self.subTest(name):
                self.assertEqual(expected, self.title(name))

    def test_requested_season_or_episode_is_focused(self):
        self.assertEqual(
            "Synthetic.Show.S02.1080p", self.title("Synthetic.Show.S01-S03.1080p", 2)
        )
        self.assertEqual(
            "Synthetic.Show.S01E05.720p",
            self.title("Synthetic.Show.S01E02.S01E05.720p", 1, 5),
        )

    def test_movies_unknown_and_ambiguous_names_stay(self):
        for name in (
            "Synthetic.Movie.2024.1080p",
            "Synthetic.Show.Special.Feature",
            "Synthetic.Show.S01E05.S02E01.720p",
        ):
            with self.subTest(name):
                self.assertEqual(name, self.title(name))


class ImdbTests(CatalogCase):
    def test_one_imdb_link_gives_its_id(self):
        self.assertEqual(
            "tt1234567",
            th_catalog.parse_imdb_id(
                content_page("https://www.imdb.com/title/tt1234567/")
            ),
        )

    def test_unclear_pages_give_none(self):
        for html in (
            content_page(),
            content_page(
                "https://www.imdb.com/title/tt1234567/",
                "https://www.imdb.com/title/tt7654321/",
            ),
            content_page("https://other.invalid/title/tt1234567/"),
            "<main>tt1234567 in text only</main>",
            content_page("https://[broken/tt1234567"),
        ):
            with self.subTest(html):
                self.assertIsNone(th_catalog.parse_imdb_id(html))

    def test_lookup_is_cached(self):
        self.site.pages["/catalogo/7"] = content_page(
            "https://imdb.com/title/tt1234567/"
        )
        for _ in range(2):
            self.assertEqual(
                "tt1234567", th_catalog.resolve_imdb_id(self.state, "/catalogo/7")
            )
        self.assertEqual(["https://th.invalid/catalogo/7"], self.site.urls)
        self.site.pages["/catalogo/8"] = content_page()
        self.assertIsNone(th_catalog.resolve_imdb_id(self.state, "/catalogo/8"))
        self.assertIsNone(th_catalog.resolve_imdb_id(self.state, "/catalogo/8"))
        self.assertEqual(2, len(self.site.urls))

    def test_only_content_pages_are_looked_up(self):
        for path in ("/download/1", "/catalogo/1?x=1", "https://other.invalid/x"):
            with self.subTest(path), self.assertRaises(th_catalog.CatalogError):
                th_catalog.resolve_imdb_id(self.state, path)
        self.assertEqual([], self.site.urls)


class FeedTests(CatalogCase):
    def test_feed_reads_one_kind_with_explicit_category(self):
        self.site.pages[key("/releases", kind="mk")] = page(
            row("r1", "Synthetic.Movie.2024.1080p"),
            row("r2", "Synthetic.Show.Special.Feature"),
            current=1,
            total=136,
        )
        result = th_catalog.read_feed(self.state, "movies")
        self.assertEqual(["https://th.invalid/releases?kind=mk"], self.site.urls)
        self.assertEqual("ok", result["status"])
        self.assertEqual(136, result["total_pages"])
        # the kind decides the category, also for names the parser cannot class
        self.assertEqual(
            [SEARCH_CAT_MOVIES, SEARCH_CAT_MOVIES],
            [r["category"] for r in result["records"]],
        )
        self.assertEqual(
            {"explicit"}, {r["category_source"] for r in result["records"]}
        )

    def test_feed_pages_through_the_list(self):
        self.site.pages[key("/releases", kind="sk", page="2")] = page(
            row("r9", "Synthetic.Show.1x02.720p"), current=2, total=68
        )
        result = th_catalog.read_feed(self.state, "shows", page=2)
        self.assertEqual(["https://th.invalid/releases?kind=sk&page=2"], self.site.urls)
        self.assertEqual(
            ("ok", 2, 68), (result["status"], result["page"], result["total_pages"])
        )
        record = result["records"][0]
        self.assertEqual("Synthetic.Show.1x02.720p", record["raw_title"])
        self.assertEqual("Synthetic.Show.S01E02.720p", record["matching_title"])

    def test_a_page_that_is_not_the_requested_one_stops(self):
        self.site.pages[key("/releases", kind="sk", page="5")] = page(
            row("r1", "Synthetic.Show.S01E01.720p"), current=1, total=68
        )
        result = th_catalog.read_feed(self.state, "shows", page=5)
        self.assertEqual(th_listing.STATUS_PAGE_MISMATCH, result["status"])
        self.assertEqual([], result["records"])

    def test_missing_kind_is_not_guessed(self):
        result = th_catalog.read_feed(make_state("", "sk"), "movies")
        self.assertEqual(th_catalog.STATUS_NOT_CONFIGURED, result["status"])
        self.assertEqual([], self.site.urls)

    def test_invalid_arguments_are_refused(self):
        for category, number in (("music", 1), ("movies", 0), ("movies", True)):
            with (
                self.subTest((category, number)),
                self.assertRaises(th_catalog.CatalogError),
            ):
                th_catalog.read_feed(self.state, category, page=number)
        with self.assertRaises(ValueError):
            th_listing.read_listing(self.state, str, first_page=0)


class SearchTests(CatalogCase):
    def test_search_without_category_uses_q_only(self):
        self.site.pages[key("/releases", q="Synthetic Movie")] = page(
            row("r1", "Synthetic.Movie.2024.1080p")
        )
        result = th_catalog.search_catalog(self.state, "  Synthetic   Movie ")
        self.assertEqual(
            ["https://th.invalid/releases?q=Synthetic+Movie"], self.site.urls
        )
        self.assertEqual("ok", result["status"])
        self.assertIsNone(result["records"][0]["match"])

    def test_category_search_adds_kind_and_native_matching(self):
        self.site.pages[key("/releases", kind="sk", q="Synthetic Show")] = page(
            row("r1", "Synthetic.Show.1x02.720p"),
            row("r2", "Synthetic.Show.Stagione.1.1080p"),
            row("r3", "Synthetic.Show.S01-S03.1080p"),
            row("r4", "Synthetic.Show.1x03.720p"),
            row("r5", "Other.Show.1x02.720p"),
            row("r6", "Synthetic.Show.Special.Feature"),
        )
        result = th_catalog.search_catalog(
            self.state, "Synthetic Show", "shows", season=1, episode=2
        )
        self.assertEqual(
            ["https://th.invalid/releases?kind=sk&q=Synthetic+Show"], self.site.urls
        )
        # complete seasons, other episodes and unnumbered names are left out;
        # the native filter still rejects a different show with the same numbering
        self.assertEqual(
            {"r1": True, "r5": False},
            {r["th"]["release_id"]: r["match"] for r in result["records"]},
        )
        self.assertEqual(2, result["numbering_excluded"])
        # the two season releases are listed apart, as possibly relevant
        self.assertEqual(
            ["r2", "r3"], [r["th"]["release_id"] for r in result["aggregates"]]
        )

    SEASON_FOUR = (
        ("single", "Synthetic.Show.S04E01.1080p.WEB"),
        ("multi", "Synthetic.Show.S04E01E02.1080p.WEB"),
        ("italian_multi", "Synthetic.Show.4x01-03.720p"),
        ("italian_single", "Synthetic.Show.4x01.720p"),
        ("complete_italian", "Synthetic.Show.Stagione.4.1080p"),
        ("complete", "Synthetic.Show.S04.1080p.WEB"),
        ("range", "Synthetic.Show.S03-S05.1080p"),
        ("other_episode", "Synthetic.Show.S04E02.1080p.WEB"),
        ("other_season", "Synthetic.Show.S05E01.1080p.WEB"),
        ("earlier_season", "Synthetic.Show.S03E01.1080p.WEB"),
        ("unnumbered", "Synthetic.Show.Special.Feature"),
    )

    def season_four(self, category="shows", **kwargs):
        self.site.pages[key("/releases", kind="sk", q="Synthetic Show")] = page(
            *(row(rid, name) for rid, name in self.SEASON_FOUR)
        )
        self.site.pages[key("/releases", q="Synthetic Show")] = self.site.pages[
            key("/releases", kind="sk", q="Synthetic Show")
        ]
        result = th_catalog.search_catalog(
            self.state, "Synthetic Show", category, **kwargs
        )
        return {r["th"]["release_id"]: r for r in result["records"]}, result

    def test_season_and_episode_exclude_complete_seasons_and_other_episodes(self):
        found, result = self.season_four(season=4, episode=1)
        self.assertEqual(
            ["single", "multi", "italian_multi", "italian_single"], list(found)
        )
        # other episodes, other seasons and the unnumbered name
        self.assertEqual(4, result["numbering_excluded"])
        self.assertTrue(all(r["match"] for r in found.values()))
        self.assertEqual(
            {
                "single": "episode",
                "multi": "multi_episode",
                "italian_multi": "multi_episode",
                "italian_single": "episode",
            },
            {rid: r["scope"] for rid, r in found.items()},
        )
        self.assertEqual((4, 1), (result["season"], result["episode"]))

    def test_season_aggregates_are_shown_apart_without_episodes(self):
        found, result = self.season_four(season=4, episode=1)
        aggregates = {r["th"]["release_id"]: r for r in result["aggregates"]}
        self.assertEqual(["complete_italian", "complete", "range"], list(aggregates))
        self.assertTrue(set(aggregates).isdisjoint(found))
        for release in aggregates.values():
            # no episode is attributed to an aggregate, nor is it called complete
            self.assertEqual([], release["th"]["episodes"])
            self.assertIsNone(release["match"])
            self.assertEqual("possible", release["relevance"])
            self.assertEqual("unverified", release["th"]["availability"])
            self.assertNotIn("E01", release["matching_title"])
        # episode releases are confirmed by their own names
        self.assertEqual(
            {"episodes"}, {r["th"]["availability"] for r in found.values()}
        )

    def test_no_aggregates_section_without_an_episode(self):
        _, result = self.season_four(season=4)
        self.assertEqual([], result["aggregates"])
        _, result = self.season_four()
        self.assertEqual([], result["aggregates"])

    def test_episode_filter_applies_without_a_category(self):
        found, _ = self.season_four(category=None, season=4, episode=1)
        self.assertEqual(
            ["single", "multi", "italian_multi", "italian_single"], list(found)
        )
        self.assertEqual({None}, {r["match"] for r in found.values()})

    def test_season_alone_keeps_its_episodes_and_complete_seasons(self):
        found, result = self.season_four(season=4)
        self.assertEqual(
            [
                "single",
                "multi",
                "italian_multi",
                "italian_single",
                "complete_italian",
                "complete",
                "range",
                "other_episode",
            ],
            list(found),
        )
        self.assertEqual(
            ("season", "season", "multi_season"),
            tuple(found[k]["scope"] for k in ("complete_italian", "complete", "range")),
        )
        self.assertEqual(3, result["numbering_excluded"])

    def test_without_season_or_episode_nothing_is_left_out(self):
        found, result = self.season_four()
        self.assertEqual(len(self.SEASON_FOUR), len(found))
        self.assertEqual(0, result["numbering_excluded"])

    def test_numbering_rules(self):
        def th(kind, seasons=(), episodes=()):
            return {"kind": kind, "seasons": list(seasons), "episodes": list(episodes)}

        match = th_catalog.numbering_matches
        self.assertTrue(match(th("episode", [4], [1]), 4, 1))
        self.assertTrue(match(th("episode", [4], [1, 2, 3]), 4, 2))
        self.assertFalse(match(th("episode", [4], [2]), 4, 1))
        self.assertFalse(match(th("season", [4]), 4, 1))
        self.assertFalse(match(th("season", [3, 4, 5]), 4, 1))
        self.assertFalse(match(th("episode", [5], [1]), 4, 1))
        self.assertTrue(match(th("season", [3, 4, 5]), 4))
        self.assertTrue(match(th("episode", [7], [1]), None, 1))
        self.assertFalse(match(th("movie"), 4))
        self.assertFalse(match(th("ambiguous", [4, 5], [1]), 4, 1))
        self.assertTrue(match(th("movie")))

    def test_season_pack_range_matches_later_seasons(self):
        self.site.pages[key("/releases", kind="sk", q="Synthetic Show")] = page(
            row("r1", "Synthetic.Show.S01-S03.1080p")
        )
        result = th_catalog.search_catalog(
            self.state, "Synthetic Show", "shows", season=3
        )
        self.assertTrue(result["records"][0]["match"])

    def test_movie_matching_rejects_series(self):
        self.site.pages[key("/releases", kind="mk", q="Synthetic")] = page(
            row("r1", "Synthetic.Movie.2024.1080p"), row("r2", "Synthetic.S01E01.720p")
        )
        result = th_catalog.search_catalog(self.state, "Synthetic", "movies")
        self.assertEqual([True, False], [r["match"] for r in result["records"]])

    def test_search_without_kind_filters_by_name_category(self):
        state = make_state("", "")
        self.site.pages[key("/releases", q="Synthetic")] = page(
            row("r1", "Synthetic.Movie.2024.1080p")
        )
        result = th_catalog.search_catalog(state, "Synthetic", "movies")
        self.assertEqual(["https://th.invalid/releases?q=Synthetic"], self.site.urls)
        self.assertEqual("name", result["records"][0]["category_source"])

    def test_empty_list_is_no_results(self):
        self.site.pages[key("/releases", q="Nothing")] = page()
        result = th_catalog.search_catalog(self.state, "Nothing")
        self.assertEqual(th_catalog.STATUS_NO_RESULTS, result["status"])

    def test_no_results_notice_is_no_results(self):
        self.site.pages[key("/releases", q="Nothing")] = (
            "<main><form><input name='q'></form><p class='rl__empty'>-</p></main>"
        )
        result = th_catalog.search_catalog(self.state, "Nothing")
        self.assertEqual(th_catalog.STATUS_NO_RESULTS, result["status"])
        self.assertEqual([], result["records"])

    def test_page_without_list_is_reported_as_unverified(self):
        self.site.pages[key("/releases", q="Nothing")] = "<main><p>-</p></main>"
        result = th_catalog.search_catalog(self.state, "Nothing")
        self.assertEqual(th_catalog.STATUS_NO_LIST, result["status"])

    def test_search_pages(self):
        self.site.pages[key("/releases", q="Synthetic", page="2")] = page(
            row("r1", "Synthetic.Movie.2024"), current=2, total=3
        )
        result = th_catalog.search_catalog(self.state, "Synthetic", page=2)
        self.assertEqual(
            ["https://th.invalid/releases?q=Synthetic&page=2"], self.site.urls
        )
        self.assertEqual((2, 3), (result["page"], result["total_pages"]))

    def test_invalid_searches_are_refused(self):
        for kwargs in (
            {"query": ""},
            {"query": "x", "category": "music"},
            {"query": "x", "imdb_id": "nm123"},
            {"query": "x", "page": 0},
        ):
            with self.subTest(kwargs), self.assertRaises(th_catalog.CatalogError):
                th_catalog.search_catalog(self.state, **kwargs)
        self.assertEqual([], self.site.urls)


class ImdbSearchTests(CatalogCase):
    def setUp(self):
        super().setUp()
        title = patch.object(
            th_catalog, "get_search_titles", return_value=["Titolo Sintetico"]
        )
        self.title = title.start()
        self.addCleanup(title.stop)

    def test_imdb_search_uses_the_italian_title_and_confirms_ids(self):
        self.site.pages[key("/releases", kind="mk", q="Titolo Sintetico")] = page(
            row("r1", "Titolo.Sintetico.2024.1080p", "/catalogo/1"),
            row("r2", "Titolo.Sintetico.2024.2160p", "/catalogo/1"),
            row("r3", "Titolo.Sintetico.1999.720p", "/catalogo/2"),
        )
        self.site.pages["/catalogo/1"] = content_page(
            "https://www.imdb.com/title/tt1234567/"
        )
        self.site.pages["/catalogo/2"] = content_page(
            "https://www.imdb.com/title/tt7654321/"
        )

        result = th_catalog.search_catalog(
            self.state, category="movies", imdb_id="tt1234567"
        )

        self.assertEqual("it", self.title.call_args.args[2])
        self.assertEqual(
            ["r1", "r2"], [r["th"]["release_id"] for r in result["records"]]
        )
        self.assertEqual({"tt1234567"}, {r["imdb_id"] for r in result["records"]})
        # one content page per media, not per release
        self.assertEqual(2, result["imdb_lookups"])
        self.assertEqual("Titolo Sintetico", result["query"])

    def test_lookups_are_capped(self):
        rows = [
            row(f"r{i}", f"Titolo.Sintetico.{2000 + i}", f"/catalogo/{i}")
            for i in range(1, 9)
        ]
        self.site.pages[key("/releases", q="Titolo Sintetico")] = page(*rows)
        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")
        self.assertEqual(th_catalog.MAX_IMDB_LOOKUPS, result["imdb_lookups"])
        self.assertEqual(3, result["imdb_unresolved"])
        self.assertEqual([], result["records"])

    def test_unknown_italian_title(self):
        self.title.return_value = []
        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")
        self.assertEqual(th_catalog.STATUS_NO_TITLE, result["status"])
        self.assertEqual([], self.site.urls)


class TitleCandidateTests(CatalogCase):
    """An IMDb ID alone tries its titles in turn; only the ID confirms."""

    def setUp(self):
        super().setUp()
        title = patch.object(
            th_catalog,
            "get_search_titles",
            return_value=[
                "Original Synthetic",
                "Titolo Sintetico",
                "Alternate Synthetic",
            ],
        )
        self.title = title.start()
        self.addCleanup(title.stop)
        self.site.pages["/catalogo/1"] = content_page(
            "https://www.imdb.com/title/tt1234567/"
        )
        self.site.pages["/catalogo/2"] = content_page(
            "https://www.imdb.com/title/tt7654321/"
        )

    def searched(self):
        return [u for u in self.site.urls if "/releases" in u]

    def test_next_title_when_the_first_finds_nothing(self):
        self.site.pages[key("/releases", q="Original Synthetic")] = page()
        self.site.pages[key("/releases", q="Titolo Sintetico")] = page(
            row("r1", "Titolo.Sintetico.2024.1080p", "/catalogo/1"),
        )
        self.site.pages[key("/releases", q="Alternate Synthetic")] = page(
            row("r9", "Alternate.Synthetic.2024.1080p", "/catalogo/1"),
        )

        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")

        self.assertEqual(["r1"], [r["th"]["release_id"] for r in result["records"]])
        self.assertEqual("Titolo Sintetico", result["query"])
        self.assertEqual(2, result["titles_tried"])
        self.assertEqual(2, len(self.searched()))

    def test_a_title_match_without_the_id_is_not_a_result(self):
        # the first title lists a release of another IMDb ID: never kept,
        # and the search goes on to the next title
        self.site.pages[key("/releases", q="Original Synthetic")] = page(
            row("r3", "Original.Synthetic.1999.720p", "/catalogo/2"),
        )
        self.site.pages[key("/releases", q="Titolo Sintetico")] = page()
        self.site.pages[key("/releases", q="Alternate Synthetic")] = page(
            row("r1", "Alternate.Synthetic.2024.1080p", "/catalogo/1"),
        )

        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")

        self.assertEqual(["r1"], [r["th"]["release_id"] for r in result["records"]])
        self.assertEqual({"tt1234567"}, {r["imdb_id"] for r in result["records"]})
        self.assertEqual(3, result["titles_tried"])

    def test_no_title_confirms_the_id(self):
        for title in self.title.return_value:
            self.site.pages[key("/releases", q=title)] = page(
                row("r3", "Original.Synthetic.1999.720p", "/catalogo/2"),
            )
        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")
        self.assertEqual([], result["records"])
        self.assertEqual(3, result["titles_tried"])

    def test_the_deadline_stops_further_titles(self):
        self.site.pages[key("/releases", q="Original Synthetic")] = page()
        deadline = time.monotonic() + 60
        with patch.object(
            th_catalog.time, "monotonic", side_effect=[deadline - 1] + [deadline] * 50
        ):
            result = th_catalog.search_catalog(
                self.state, imdb_id="tt1234567", deadline=deadline
            )
        self.assertEqual(1, result["titles_tried"])
        self.assertEqual(1, len(self.searched()))

    def test_a_site_error_stops_further_titles(self):
        # no page for the first title: the fake site answers with an error
        result = th_catalog.search_catalog(self.state, imdb_id="tt1234567")
        self.assertNotIn(
            result["status"],
            (th_catalog.th_listing.STATUS_OK, th_catalog.STATUS_NO_RESULTS),
        )
        self.assertEqual(1, result["titles_tried"])

    def test_a_typed_title_is_the_only_search(self):
        self.site.pages[key("/releases", q="Typed Title")] = page()
        result = th_catalog.search_catalog(
            self.state, query="Typed Title", imdb_id="tt1234567"
        )
        self.title.assert_not_called()
        self.assertEqual(1, result["titles_tried"])


class RouteTests(unittest.TestCase):
    def setUp(self):
        from quasarr.providers import shared_state
        from quasarr.storage import config
        from quasarr.storage.config import Config
        from quasarr.storage.sqlite_database import DataBase

        tmp = tempfile.TemporaryDirectory()
        saved = shared_state.values, shared_state.lock
        shared_state.values = {
            "configfile": os.path.join(tmp.name, "Quasarr.ini"),
            "dbfile": os.path.join(tmp.name, "Quasarr.db"),
        }
        shared_state.lock = None
        config._encryption_params.clear()

        def restore():
            shared_state.values, shared_state.lock = saved
            config._encryption_params.clear()
            tmp.cleanup()

        self.addCleanup(restore)
        Config("API").save("key", "unit-key")
        self.state = SimpleNamespace(
            values={"config": Config, "database": DataBase, "user_agent": "Unit/1.0"}
        )
        from quasarr.api.th import setup_th_routes
        from quasarr.providers.auth import add_auth_hook

        self.app = Bottle()
        add_auth_hook(self.app)
        setup_th_routes(self.app, self.state)
        self.invalidate = patch.object(th_session, "invalidate_session").start()
        self.addCleanup(patch.stopall)

    def call(self, method, path, body=None, key="unit-key"):
        environ = {}
        setup_testing_defaults(environ)
        path, _, query = path.partition("?")
        data = json.dumps(body).encode() if body is not None else b""
        environ.update(
            REQUEST_METHOD=method,
            PATH_INFO=path,
            QUERY_STRING=query,
            CONTENT_TYPE="application/json",
            CONTENT_LENGTH=str(len(data)),
        )
        environ["wsgi.input"] = BytesIO(data)
        if key:
            environ["HTTP_X_API_KEY"] = key
        status = []
        out = b"".join(self.app(environ, lambda s, h, e=None: status.append(s)))
        code = int(status[0].split()[0])
        try:
            return code, json.loads(out)
        except ValueError:
            return code, out.decode()

    def test_settings_round_trip_without_returning_secrets(self):
        from quasarr.storage.config import Config

        code, data = self.call(
            "PUT",
            "/api/th/settings",
            {
                "hostname": "th.invalid",
                "user": "unituser",
                "password": " pässwörd ",
                "movies_kind": "mk",
                "shows_kind": "sk",
                "releases_path": "/releases",
            },
        )
        self.assertEqual(200, code)
        self.assertEqual(
            {
                "hostname": "th.invalid",
                "user_set": True,
                "password_set": True,
                "releases_path": "/releases",
                "movies_kind": "mk",
                "shows_kind": "sk",
                "downloads_enabled": False,
                "skip_login": False,
            },
            data["settings"],
        )
        self.assertNotIn("pässwörd", json.dumps(data))
        self.assertEqual(" pässwörd ", Config("TH").get("password"))
        self.invalidate.assert_called_once()

        # empty credential fields keep the stored values and the session
        self.invalidate.reset_mock()
        code, _ = self.call(
            "PUT", "/api/th/settings", {"user": "", "password": "", "shows_kind": "sk2"}
        )
        self.assertEqual(200, code)
        self.assertEqual(" pässwörd ", Config("TH").get("password"))
        self.assertEqual("sk2", Config("TH").get("shows_kind"))
        self.invalidate.assert_not_called()

    def test_invalid_settings_change_nothing(self):
        from quasarr.storage.config import Config

        for body in (
            {"hostname": "https://th.invalid/x"},
            {"releases_path": "//other.invalid"},
            {"movies_kind": "a&b"},
            {"movies_kind": "ok", "hostname": "bad host"},
        ):
            with self.subTest(body):
                code, data = self.call("PUT", "/api/th/settings", body)
                self.assertEqual(400, code)
                self.assertFalse(data["success"])
        self.assertEqual("", Config("TH").get("movies_kind"))

    def test_api_needs_the_key(self):
        for key_value, expected in ((None, 401), ("wrong", 403)):
            with self.subTest(key_value):
                code, _ = self.call("GET", "/api/th/settings", key=key_value)
                self.assertEqual(expected, code)

    def test_bad_requests_are_400(self):
        for path in (
            "/api/th/feed?category=music",
            "/api/th/feed?category=movies&page=x",
            "/api/th/search?q=",
            "/api/th/search?q=x&imdb=nm1",
        ):
            with self.subTest(path):
                code, data = self.call("GET", path)
                self.assertEqual(400, code)
                self.assertFalse(data["success"])
        code, _ = self.call("POST", "/api/th/imdb", {"media_path": "/download/1"})
        self.assertEqual(400, code)

    def test_search_route_passes_its_arguments(self):
        with patch.object(
            th_catalog, "search_catalog", return_value={"status": "ok"}
        ) as search:
            code, data = self.call(
                "GET",
                "/api/th/search?q=Nome%20%C3%A8&category=shows&page=2&season=1&episode=3&imdb=tt1234567",
            )
        self.assertEqual(200, code)
        kwargs = search.call_args.kwargs
        self.assertEqual(
            ("Nome è", "shows", 2, "tt1234567", 1, 3),
            (
                kwargs["query"],
                kwargs["category"],
                kwargs["page"],
                kwargs["imdb_id"],
                kwargs["season"],
                kwargs["episode"],
            ),
        )

    def test_page_renders_without_site_data(self):
        code, html = self.call("GET", "/th", key=None)
        self.assertEqual(200, code)
        self.assertIn("TH metadata", html)
        self.assertIn("for content you have the right to download", html)
        self.assertNotIn("<a class='ph-host'", html)


if __name__ == "__main__":
    unittest.main()
