# -*- coding: utf-8 -*-
"""Episodes of TH season releases: only a thanked version's file names confirm them.

Synthetic series pages shaped like the sanitized live captures: one release
panel holding a version tab and a ``div.rel-season`` per version (UHD, FHD,
HEVC), each locked or showing its own link block; files split into archive
parts and repeated per mirror; a watch tracker listing every planned episode.
No network.
"""

import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from quasarr.search.sources import th_catalog, th_download, th_newznab, th_seasons

HOST = "th.invalid"
PAGE = "/catalogo/7"
GB = 1024**3
EPISODE_SIZE = th_seasons._episode_size("1,4 GB per episodio")


def files(episodes, quality, parts=3, mirror="m1"):
    names = []
    for e in episodes:
        for part in range(1, parts + 1):
            base = f"Synthetic.Show.S04E{e:02d}.{quality}.WEB.part{part}"
            names.append(f"https://{mirror}.invalid/f/{base}.rar")
        names.append(
            f"https://{mirror}.invalid/f/Synthetic.Show.S04E{e:02d}.{quality}.rev"
        )
    return names


def version(
    index, tab, heading, episodes=None, quality="2160p", size="1,4 GB per episodio"
):
    """One series version: locked when ``episodes`` is None."""
    if episodes is None:
        body = (
            "<div class='ll'><button data-thanks data-release-key='k'>"
            "Ringrazia e sblocca</button></div>"
        )
    else:
        cards = ""
        for mirror in ("m1", "m2"):
            items = "".join(
                f"<li><a href='{u}'>{u.rsplit('/', 1)[-1]}</a></li>"
                for u in files(episodes, quality, mirror=mirror)
            )
            cards += (
                f"<section class='hl-card rel-host'><span class='hl-card__name'>{mirror}"
                f"</span><ol class='hl-list'>{items}</ol>"
                "<a class='hl-premium' href='https://promo.invalid/p'>Premium</a></section>"
            )
        body = (
            "<div class='rel-episodes'><section class='rel-episode'>"
            f"<h3>Stagione 4 · Episodi ({len(episodes)} di 10)</h3>"
            f"<div class='hl' data-hl data-hl-package='pkg'>{cards}</div></section></div>"
        )
    return (
        f"<button class='vx5-version' data-season-tab='{index}'>{tab}</button>",
        f"<div class='rel-season' data-season-panel='{index}'><section class='vm'>"
        f"<header class='vm-head'><h3>{heading}</h3><span class='vm-size'>{size}</span>"
        f"</header></section>{body}</div>",
    )


def series_page(*versions):
    tracker = "".join(
        f"<button class='wt-ep' data-wt-ep='{n}'>{n}</button>" for n in range(1, 11)
    )
    return (
        "<details class='wt-season' data-wt-season='4' data-wt-total='10'>"
        f"<div class='wt-grid'>{tracker}</div></details>"
        "<article class='rel-panel' data-version-key=''><div class='vx5-versions'>"
        + "".join(v[0] for v in versions)
        + "</div>"
        + "".join(v[1] for v in versions)
        + "</article>"
    )


UHD = "Synthetic.Show.S04.2160p.WEB-DL.H.265-GRP.mkv"
FHD = "Synthetic.Show.S04.1080p.WEB-DL.H.264-GRP.mkv"
HEVC = "Synthetic.Show.S04.1080p.WEB-DL.H.265-GRP.mkv"


def three_versions(uhd=(1, 2, 3), fhd=None, hevc=None):
    return series_page(
        version(0, "UHD 2160p · H.265", "WEB-DL Stagione 4 (2160p)", uhd, "2160p"),
        version(1, "FHD 1080p · H.264", "WEB-DL Stagione 4 (1080p)", fhd, "1080p"),
        version(2, "HEVC 1080p · H.265", "WEB-DL Stagione 4 (1080p)", hevc, "1080p"),
    )


class FileEpisodeTests(unittest.TestCase):
    def test_parts_and_recovery_files_name_one_episode(self):
        for name, expected in (
            ("Show.S04E02.2160p.part01.rar", {(4, 2)}),
            ("Show.S04E02.2160p.part12.rar", {(4, 2)}),
            ("Show.S04E02.2160p.rev", {(4, 2)}),
            ("Show.S04E01E02.mkv", {(4, 1), (4, 2)}),
            ("Show.S04E01-E03.mkv", {(4, 1), (4, 2), (4, 3)}),
            ("Show.S04.2160p.part1.rar", set()),
            ("Show.S04E02x.part1.rar", set()),
        ):
            with self.subTest(name):
                self.assertEqual(
                    expected, th_download.file_episodes(f"https://m.invalid/f/{name}")
                )


class VersionTests(unittest.TestCase):
    def read(self, html, name, episode=None):
        return th_download.extract_links(
            html, name, HOST, th_download.th_metadata.parse_resolution(name), episode
        )

    def test_confirmed_episodes_ignore_parts_mirrors_and_counts(self):
        result = self.read(three_versions(), UHD)
        self.assertEqual("ready", result.state)
        # 3 episodes x (3 parts + 1 recovery file) x 2 mirrors
        self.assertEqual(24, len(result.links))
        self.assertEqual([(4, 1), (4, 2), (4, 3)], result.episodes)
        self.assertEqual({"m1", "m2"}, {link[1] for link in result.links})
        self.assertNotIn("promo.invalid", " ".join(link[0] for link in result.links))
        self.assertEqual(EPISODE_SIZE, result.episode_size)

    def test_non_consecutive_episodes_stay_exact(self):
        result = self.read(three_versions(uhd=(1, 2, 5)), UHD)
        self.assertEqual([(4, 1), (4, 2), (4, 5)], result.episodes)

    def test_locked_versions_confirm_nothing(self):
        for name in (FHD, HEVC):
            with self.subTest(name):
                result = self.read(three_versions(), name)
                self.assertEqual("waiting", result.state)
                self.assertEqual([], result.episodes)

    def test_versions_are_told_apart_by_resolution_then_codec(self):
        page = three_versions(uhd=(1,), fhd=(1, 2), hevc=(3,))
        self.assertEqual([(4, 1)], self.read(page, UHD).episodes)
        self.assertEqual([(4, 1), (4, 2)], self.read(page, FHD).episodes)
        self.assertEqual([(4, 3)], self.read(page, HEVC).episodes)

    def test_no_association_unless_exactly_one_version_fits(self):
        page = three_versions(uhd=(1,), fhd=(1, 2), hevc=(3,))
        for name in (
            "Synthetic.Show.S04.1080p.WEB-DL-GRP.mkv",  # no codec, two 1080p versions
            "Synthetic.Show.S04.720p.WEB-DL.H.264-GRP.mkv",  # no 720p version
        ):
            with self.subTest(name):
                self.assertEqual("unrecognized", self.read(page, name).state)
        # a version stating no resolution could be any release's
        vague = series_page(
            version(0, "UHD 2160p", "Stagione 4 (2160p)", (1,), "2160p"),
            version(1, "Extra", "Stagione 4", (2,), "1080p"),
        )
        self.assertEqual("unrecognized", self.read(vague, UHD).state)

    def test_one_episode_takes_only_its_files(self):
        result = self.read(three_versions(), UHD, (4, 2))
        self.assertEqual("ready", result.state)
        self.assertEqual(8, len(result.links))
        self.assertEqual([(4, 2)], result.episodes)
        missing = self.read(three_versions(), UHD, (4, 4))
        self.assertEqual("unrecognized", missing.state)
        self.assertTrue(missing.mismatch)

    def test_movie_pages_keep_their_version_key(self):
        page = (
            "<article class='rel-panel' data-version-key='synthetic movie 2024 1080p web'>"
            "<section class='vm'><header class='vm-head'><h3>WEB 1080p</h3></header></section>"
            "<div class='rel-links'><div class='hl' data-hl-password='pw'>"
            "<section class='hl-card'><span class='hl-card__name'>m1</span><ol class='hl-list'>"
            "<li><a href='https://m1.invalid/f/Synthetic.Movie.2024.1080p.part1.rar'>a</a></li>"
            "</ol></section></div></div></article>"
        )
        result = self.read(page, "Synthetic.Movie.2024.1080p.WEB")
        self.assertEqual(
            ("ready", "pw", 1), (result.state, result.password, len(result.links))
        )

    def test_season_details_report_confirmed_episodes_per_version(self):
        details = th_seasons.parse_season_details(three_versions(uhd=(1, 2, 5)))
        self.assertEqual(
            [
                (False, ["S04E01", "S04E02", "S04E05"]),
                (True, []),
                (True, []),
            ],
            [(v["locked"], v["confirmed_episodes"]) for v in details["version_panels"]],
        )


def aggregate(name, rid, imdb="tt0000002"):
    th = th_download.th_metadata
    return {
        "title": name,
        "imdb_id": imdb,
        "match": None,
        "size": 14 * GB,
        "date": "Mon, 07 Dec 2026 10:00:00 +0000",
        "th": {
            "media_path": PAGE,
            "release_id": rid,
            "kind": th.KIND_SEASON,
            "seasons": [4],
            "episodes": [],
        },
    }


class NewznabEpisodeTests(unittest.TestCase):
    def setUp(self):
        sections = {"Hostnames": {"th": HOST}, "TH": {"downloads_enabled": True}}
        self.state = SimpleNamespace(
            values={
                "config": lambda n: SimpleNamespace(get=sections[n].get),
                "internal_address": "http://quasarr.invalid",
            }
        )
        self.page = three_versions(uhd=(1, 2, 5))
        self.reads = []
        th_download._page_cache.clear()
        self.addCleanup(th_download._page_cache.clear)

        def fetch(shared_state, method, url, **kwargs):
            self.reads.append((method, url))
            return SimpleNamespace(
                status_code=200,
                text=self.page,
                content=self.page.encode(),
                headers={"Content-Type": "text/html; charset=utf-8"},
                raise_for_status=lambda: None,
            )

        for p in (
            patch.object(th_download.th_session, "fetch_via_requests_session", fetch),
            patch(
                "quasarr.providers.utils.Config",
                lambda n: SimpleNamespace(get=lambda k: "key"),
            ),
        ):
            p.start()
            self.addCleanup(p.stop)

    def search(self, episode, aggregates):
        result = {"records": [], "aggregates": aggregates, "query": "Synthetic Show"}
        with patch.object(th_catalog, "search_catalog", return_value=result):
            return th_newznab.Source().search(
                self.state,
                time.time(),
                5000,
                "tt0000002",
                season="4",
                episode=str(episode),
            )

    def test_one_release_per_confirmed_episode_of_the_thanked_version(self):
        aggregates = [aggregate(UHD, "u1"), aggregate(FHD, "f1"), aggregate(HEVC, "h1")]
        for episode, expected in ((2, 1), (5, 1), (3, 0), (4, 0)):
            with self.subTest(episode=episode):
                found = self.search(episode, aggregates)
                self.assertEqual(expected, len(found))
        found = self.search(2, aggregates)[0]["details"]
        self.assertEqual(
            "Synthetic.Show.S04E02.2160p.WEB-DL.H.265-GRP.mkv", found["title"]
        )
        self.assertEqual(EPISODE_SIZE, found["size"])
        payload = parse_qs(urlsplit(found["link"]).query)["payload"][0]
        self.assertTrue(payload)
        # one page read for all searches and versions within the cache time
        self.assertEqual(1, len(self.reads))

    def test_season_searches_read_no_page(self):
        result = {"records": [], "aggregates": [], "query": "Synthetic Show"}
        with patch.object(th_catalog, "search_catalog", return_value=result):
            th_newznab.Source().search(
                self.state, time.time(), 5000, "tt0000002", season="4"
            )
        self.assertEqual([], self.reads)

    def test_wrong_imdb_or_counts_alone_offer_nothing(self):
        self.assertEqual([], self.search(2, [aggregate(UHD, "u1", imdb="tt0000009")]))
        self.page = three_versions(
            uhd=None
        )  # locked: "(3 di 10)" is not shown, nothing named
        th_download._page_cache.clear()
        self.assertEqual([], self.search(2, [aggregate(UHD, "u1")]))

    def test_grab_of_one_episode_sends_only_its_files(self):
        url = th_download.release_url(HOST, PAGE, "u1", (4, 2))
        self.assertTrue(url.endswith("#release-u1:S04E02"))
        source = th_download.Source()
        self.assertEqual("th:u1:S04E02", source.get_package_identity(url))
        self.assertEqual(
            "th:u1",
            source.get_package_identity(th_download.release_url(HOST, PAGE, "u1")),
        )
        result = source.get_download_links(
            self.state, url, [], "Synthetic.Show.S04E02.2160p.WEB-DL.H.265-GRP.mkv", ""
        )
        self.assertEqual(8, len(result["links"]))
        self.assertTrue(all("S04E02" in link[0] for link in result["links"]))
        # the whole season release takes every confirmed episode
        whole = source.get_download_links(
            self.state, th_download.release_url(HOST, PAGE, "u1"), [], UHD, ""
        )
        self.assertEqual(24, len(whole["links"]))
        with self.assertRaises(ValueError):
            th_download.release_url(HOST, PAGE, "u1:S04E02")


if __name__ == "__main__":
    unittest.main()
