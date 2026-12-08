# -*- coding: utf-8 -*-
"""The experimental read-only TH source: synthetic list results only."""

import time
import unittest
from unittest.mock import patch

from quasarr.constants import (
    FEED_REQUEST_TIMEOUT_SECONDS,
    SEARCH_CAT_MOVIES,
    SEARCH_CAT_MUSIC,
    SEARCH_CAT_SHOWS,
    SEARCH_FANOUT_DEADLINE_SECONDS,
    SEARCH_REQUEST_TIMEOUT_SECONDS,
)
from quasarr.search.sources import th_listing, th_source
from quasarr.search.sources.th_metadata import parse_release_page

NAMES = (
    "Synthetic.Movie.2024.1080p.WEB.H264-GRP",
    "Other.Movie.2023.2160p.WEB.x265-GRP",
    "Synthetic.Show.S01E02.1080p.WEB.x265-GRP",
    "Synthetic.Show.S02.1080p.WEB.x265-GRP",
    "Synthetic.Show.Special.Feature",  # unknown
    "Synthetic.Show.S01E05.S02E01.720p",  # ambiguous
)


def records():
    rows = "".join(
        f"<li class='rl-row' data-release-id='r{i}'>"
        f"<span class='rl-row__name' title='{name}'>{name}</span>"
        "<time datetime='2026-01-02T03:04:05Z'></time>"
        "<span class='rl-cell--size'>1,5 GiB</span></li>"
        for i, name in enumerate(NAMES)
    )
    page = parse_release_page(f"<ol class='rl__list'>{rows}</ol>")
    return [th_listing.to_record(r) for r in page.releases]


def page_url(n):
    return f"https://th.invalid/list?page={n}"


class SourceCase(unittest.TestCase):
    def setUp(self):
        self.listing = th_listing.ThListing(
            status=th_listing.STATUS_OK, records=records(), pages_read=1
        )
        self.read = patch.object(
            th_source.th_listing,
            "read_listing",
            side_effect=lambda *a, **k: self.listing,
        ).start()
        self.mark = patch.object(th_source, "mark_hostname_issue").start()
        self.clear = patch.object(th_source, "clear_hostname_issue").start()
        self.addCleanup(patch.stopall)
        self.source = th_source.Source(page_url, max_pages=2)

    def titles(self, releases):
        return [r["details"]["title"] for r in releases]


class RegistrationTests(unittest.TestCase):
    def test_th_is_not_a_registered_source(self):
        from quasarr.search.sources.templates import get_template_keys

        self.assertNotIn("th", get_template_keys())
        self.assertFalse(
            th_source.__name__.startswith("quasarr.search.sources.templates")
        )

    def test_constructor_validates_its_arguments(self):
        with self.assertRaises(ValueError):
            th_source.Source("https://th.invalid/list")
        for bad in (0, 21, True, "2"):
            with self.subTest(bad), self.assertRaises(ValueError):
                th_source.Source(page_url, max_pages=bad)


class FeedTests(SourceCase):
    def test_movie_feed_has_only_movies(self):
        releases = self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
        self.assertEqual(
            [
                "Synthetic.Movie.2024.1080p.WEB.H264-GRP",
                "Other.Movie.2023.2160p.WEB.x265-GRP",
            ],
            self.titles(releases),
        )

    def test_show_feed_has_episodes_and_seasons(self):
        releases = self.source.feed(None, time.time(), SEARCH_CAT_SHOWS + 40)
        self.assertEqual(
            [
                "Synthetic.Show.S01E02.1080p.WEB.x265-GRP",
                "Synthetic.Show.S02.1080p.WEB.x265-GRP",
            ],
            self.titles(releases),
        )

    def test_unknown_and_ambiguous_names_are_never_returned(self):
        everything = self.titles(
            self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
            + self.source.feed(None, time.time(), SEARCH_CAT_SHOWS)
        )
        self.assertNotIn("Synthetic.Show.Special.Feature", everything)
        self.assertNotIn("Synthetic.Show.S01E05.S02E01.720p", everything)

    def test_unsupported_category_reads_nothing(self):
        self.assertEqual([], self.source.feed(None, time.time(), SEARCH_CAT_MUSIC))
        self.read.assert_not_called()

    def test_releases_are_metadata_only(self):
        for release in self.source.feed(None, time.time(), SEARCH_CAT_MOVIES):
            self.assertEqual("metadata", release["type"])
            self.assertEqual(
                {"title", "hostname", "imdb_id", "size", "date"},
                set(release["details"]),
            )
            self.assertNotIn("link", release["details"])
            self.assertNotIn("source", release["details"])
            self.assertEqual("th", release["details"]["hostname"])
            self.assertEqual(1536 * 1024 * 1024, release["details"]["size"])
            self.assertEqual(
                "Fri, 02 Jan 2026 03:04:05 +0000", release["details"]["date"]
            )
            self.assertIn("release_id", release["th"])

    def test_feed_uses_the_shared_deadline_and_feed_timeout(self):
        start = time.time() - (SEARCH_FANOUT_DEADLINE_SECONDS - 10)
        before = time.monotonic()
        self.source.feed(None, start, SEARCH_CAT_MOVIES)
        kwargs = self.read.call_args.kwargs
        self.assertAlmostEqual(before + 10, kwargs["deadline"], delta=1)
        self.assertEqual(FEED_REQUEST_TIMEOUT_SECONDS, kwargs["timeout"])
        self.assertEqual(2, kwargs["max_pages"])
        self.assertIs(page_url, self.read.call_args.args[1])

    def test_spent_budget_gives_a_passed_deadline(self):
        self.source.feed(None, time.time() - 600, SEARCH_CAT_MOVIES)
        self.assertLessEqual(self.read.call_args.kwargs["deadline"], time.monotonic())


class IssueTests(SourceCase):
    def test_markup_changes_are_hostname_issues(self):
        for status in (*th_listing.MARKUP_STATUSES, th_listing.STATUS_TOO_LARGE):
            with self.subTest(status):
                self.mark.reset_mock()
                self.listing = th_listing.ThListing(status=status)
                self.assertEqual(
                    [], self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
                )
                self.mark.assert_called_once_with("th", "feed", f"TH list {status}")

    def test_success_clears_the_issue(self):
        self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
        self.clear.assert_called_once_with("th")
        self.mark.assert_not_called()

    def test_request_failures_neither_mark_nor_clear(self):
        for status in (*th_listing.REQUEST_STATUSES, th_listing.STATUS_DEADLINE):
            if status == th_listing.STATUS_TOO_LARGE:
                continue
            with self.subTest(status):
                self.listing = th_listing.ThListing(status=status)
                self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
        self.mark.assert_not_called()
        self.clear.assert_not_called()

    def test_records_read_before_a_failure_are_kept(self):
        self.listing.status = th_listing.STATUS_NETWORK_ERROR
        releases = self.source.feed(None, time.time(), SEARCH_CAT_MOVIES)
        self.assertEqual(2, len(releases))


class SearchTests(SourceCase):
    def test_title_phrase_filters_with_the_native_filter(self):
        releases = self.source.search(
            None, time.time(), SEARCH_CAT_MOVIES, "Synthetic Movie"
        )
        self.assertEqual(
            ["Synthetic.Movie.2024.1080p.WEB.H264-GRP"], self.titles(releases)
        )
        self.assertEqual(
            SEARCH_REQUEST_TIMEOUT_SECONDS, self.read.call_args.kwargs["timeout"]
        )

    def test_season_and_episode_are_matched(self):
        args = (None, time.time(), SEARCH_CAT_SHOWS, "Synthetic Show")
        self.assertEqual(
            ["Synthetic.Show.S01E02.1080p.WEB.x265-GRP"],
            self.titles(self.source.search(*args, season=1, episode=2)),
        )
        self.assertEqual([], self.source.search(*args, season=1, episode=3))

    def test_imdb_ids_and_empty_phrases_read_nothing(self):
        for phrase in ("", "tt1234567"):
            with self.subTest(phrase):
                self.assertEqual(
                    [], self.source.search(None, time.time(), SEARCH_CAT_MOVIES, phrase)
                )
        self.read.assert_not_called()

    def test_search_marks_issues_as_search(self):
        self.listing = th_listing.ThListing(status=th_listing.STATUS_MISSING_LIST)
        self.source.search(None, time.time(), SEARCH_CAT_MOVIES, "Synthetic Movie")
        self.mark.assert_called_once_with("th", "search", "TH list missing_list")


if __name__ == "__main__":
    unittest.main()
