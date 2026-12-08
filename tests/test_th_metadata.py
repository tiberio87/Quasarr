# -*- coding: utf-8 -*-

import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from quasarr.providers.utils import convert_to_mb
from quasarr.search.sources import th_metadata
from quasarr.search.sources.th_metadata import (
    KIND_AMBIGUOUS,
    KIND_EPISODE,
    KIND_MOVIE,
    KIND_SEASON,
    KIND_UNKNOWN,
    STATUS_EMPTY,
    STATUS_ERROR,
    STATUS_MISSING_LIST,
    STATUS_OK,
    classify,
    parse_dynamic_range,
    parse_languages,
    parse_published,
    parse_release_page,
    parse_resolution,
)


def row(
    release_id="r1",
    media_id="m1",
    name="Synthetic.Movie.2024.Multi.1080p.WEB.H264-GRP",
    shown=None,
    title="Synthetic Movie",
    published="2026-01-02T03:04:05Z",
    specs=("<span class='q-res-a'>1080p</span><span class='q-cod-b'>H.264</span>"),
    audio="DTS-HD MA 5.1",
    disc="WEB-DL",
    bitrate="8.5 Mbps",
    langs="ITA, ENG",
    size="4,2 GiB",
):
    attrs = []
    if release_id is not None:
        attrs.append(f'data-release-id="{release_id}"')
    if media_id is not None:
        attrs.append(f'data-media-id="{media_id}"')
    parts = [f"<li class='rl-row' {' '.join(attrs)}>"]
    if name is not None:
        title_attr = f' title="{name}"' if name else ""
        parts.append(f"<span class='rl-row__name'{title_attr}>{shown or name}</span>")
    if title is not None:
        parts.append(f"<div class='rl-row__meta'><a href='/media/m'>{title}</a></div>")
    if published is not None:
        parts.append(f"<time datetime='{published}'>shown date</time>")
    if specs is not None:
        parts.append(f"<div class='rl-row__specs'>{specs}</div>")
    if audio is not None:
        parts.append(f"<span class='rl-cell--audio' title='{audio}'>DTS</span>")
    if disc is not None:
        parts.append(f"<span class='rl-tag--disc'>{disc}</span>")
    if bitrate is not None:
        parts.append(f"<span class='rl-bitrate'>{bitrate}</span>")
    if langs is not None:
        parts.append(f"<span class='rl-cell--langs' title='{langs}'>IT EN</span>")
    if size is not None:
        parts.append(f"<span class='rl-cell--size'>{size}</span>")
    parts.append("</li>")
    return "".join(parts)


def nav(label):
    return (
        f"<nav class='rl__pages' aria-label='{label}'>"
        "<a href='?p=1'>1</a><a href='?p=2'>2</a></nav>"
    )


def page(*rows, pages=""):
    return (
        "<html><body><main><ol class='rl__list'>"
        + "".join(rows)
        + "</ol>"
        + pages
        + "</main></body></html>"
    )


def only(html):
    result = parse_release_page(html)
    assert result.status == STATUS_OK, result.status
    assert len(result.releases) == 1, result.releases
    return result.releases[0]


def specs_of(*tokens):
    return "".join(f"<span class='v{i}-z'>{t}</span>" for i, t in enumerate(tokens))


class ThRowFieldTests(unittest.TestCase):
    def test_reads_every_field_of_a_complete_row(self):
        release = only(page(row()))

        self.assertEqual("r1", release.release_id)
        self.assertEqual("m1", release.media_id)
        self.assertEqual("Synthetic.Movie.2024.Multi.1080p.WEB.H264-GRP", release.name)
        self.assertEqual("Synthetic Movie", release.title)
        self.assertEqual(
            datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc), release.published
        )
        self.assertEqual("1080p", release.resolution)
        self.assertEqual([], release.dynamic_range)
        self.assertEqual("H.264", release.codec)
        self.assertEqual("DTS-HD MA 5.1", release.audio)
        self.assertEqual("WEB-DL", release.release_type)
        self.assertEqual("8.5 Mbps", release.bitrate)
        self.assertEqual(["ITA", "ENG"], release.languages)
        self.assertEqual(int(4.2 * 1024), release.size_mb)
        self.assertEqual(KIND_MOVIE, release.kind)

    def test_codecs_from_specs(self):
        for token in ("x264", "HEVC", "x265", "AV1"):
            with self.subTest(token):
                specs = specs_of("1080p", token)
                self.assertEqual(token, only(page(row(specs=specs))).codec)

    def test_full_name_comes_from_title_when_display_is_truncated(self):
        full = "Synthetic.Long.Movie.Name.2024.Multi.2160p.UHD.BluRay.x265-GRP"
        release = only(page(row(name=full, shown="Synthetic.Long.Movie.Na…")))
        self.assertEqual(full, release.name)

    def test_name_falls_back_to_text_without_title(self):
        html = page(row()).replace(
            ' title="Synthetic.Movie.2024.Multi.1080p.WEB.H264-GRP"', ""
        )
        self.assertEqual(
            "Synthetic.Movie.2024.Multi.1080p.WEB.H264-GRP", only(html).name
        )


class ThResolutionTests(unittest.TestCase):
    def test_resolutions_from_specs_with_varying_classes(self):
        cases = {
            "720p": "<b class='x1'>720p</b><i class='x2'>x264</i>",
            "1080p": "<span class='spec-z9'>1080p</span><span>HEVC</span>",
            "2160p": "<em class='k-77'>2160p</em><em class='k-78'>x265</em>",
        }
        for expected, specs in cases.items():
            with self.subTest(expected):
                html = page(row(name="Synthetic.Movie.2024", specs=specs))
                self.assertEqual(expected, only(html).resolution)

    def test_4k_and_uhd_mean_2160p(self):
        for token in ("4K", "4k", "UHD", "uhd"):
            with self.subTest(token):
                html = page(row(name="Synthetic.Movie.2024", specs=specs_of(token)))
                self.assertEqual("2160p", only(html).resolution)

    def test_explicit_lines_win_over_4k_label(self):
        self.assertEqual("2160p", parse_resolution("4K 2160p"))
        self.assertEqual("1080p", parse_resolution("1080p"))

    def test_resolution_falls_back_to_release_name(self):
        cases = {
            "Synthetic.Movie.2024.720p.WEB": "720p",
            "Synthetic.Movie.2024.4K.WEB": "2160p",
            "Synthetic.Movie.2024.UHD.BluRay": "2160p",
        }
        for name, expected in cases.items():
            with self.subTest(name):
                release = only(page(row(name=name, specs="")))
                self.assertEqual(expected, release.resolution)
        self.assertIsNone(
            only(page(row(name="Synthetic.Movie.2024", specs=""))).resolution
        )

    def test_4k_and_uhd_inside_words_are_not_resolutions(self):
        for text in ("Synthetic4K", "4KB", "UHDTV2", "x264"):
            with self.subTest(text):
                self.assertIsNone(parse_resolution(text))


class ThDynamicRangeTests(unittest.TestCase):
    def test_hdr_is_kept_apart_from_resolution(self):
        specs = specs_of("4K", "HDR10+", "Dolby Vision", "HEVC")
        release = only(page(row(name="Synthetic.Movie.2024", specs=specs)))

        self.assertEqual("2160p", release.resolution)
        self.assertEqual(["DV", "HDR10+"], release.dynamic_range)
        self.assertEqual("HEVC", release.codec)

    def test_formats(self):
        cases = {
            "HDR": ["HDR"],
            "HDR10": ["HDR10"],
            "HDR10+": ["HDR10+"],
            "HDR10Plus": ["HDR10+"],
            "DV": ["DV"],
            "DoVi": ["DV"],
            "Dolby Vision": ["DV"],
            "HLG": ["HLG"],
            "DV HDR10": ["DV", "HDR10"],
            "2160p": [],
            "DVDRip": [],
            "SDR": [],
        }
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(expected, parse_dynamic_range(text))

    def test_dynamic_range_falls_back_to_release_name(self):
        name = "Synthetic.Movie.2024.2160p.DV.HDR.WEB.H265-GRP"
        release = only(page(row(name=name, specs=specs_of("2160p"))))
        self.assertEqual(["DV", "HDR"], release.dynamic_range)
        self.assertEqual("2160p", release.resolution)


class ThKindTests(unittest.TestCase):
    def assertKind(self, name, kind, seasons, episodes):
        self.assertEqual((kind, seasons, episodes), classify(name), name)

    def test_movies_need_a_year(self):
        self.assertKind("Synthetic.Movie.2024.1080p.WEB", KIND_MOVIE, [], [])
        self.assertKind("Synthetic.Movie.1999.720p", KIND_MOVIE, [], [])

    def test_single_episodes(self):
        self.assertKind("Synthetic.Show.S02E07.1080p.WEB", KIND_EPISODE, [2], [7])
        self.assertKind("Synthetic.Show.s01e10.720p.WEB", KIND_EPISODE, [1], [10])
        self.assertKind("Synthetic.Show.S01.E03.720p", KIND_EPISODE, [1], [3])
        self.assertKind("Synthetic.Show.1x02.720p", KIND_EPISODE, [1], [2])

    def test_multi_episodes(self):
        self.assertKind("Synthetic.Show.S01E01E02.1080p", KIND_EPISODE, [1], [1, 2])
        self.assertKind("Synthetic.Show.S01E01-E03.1080p", KIND_EPISODE, [1], [1, 2, 3])
        self.assertKind("Synthetic.Show.S01E01-03.1080p", KIND_EPISODE, [1], [1, 2, 3])
        self.assertKind("Synthetic.Show.S01E01.E02.1080p", KIND_EPISODE, [1], [1, 2])
        self.assertKind("Synthetic.Show.1x02-03.720p", KIND_EPISODE, [1], [2, 3])

    def test_resolution_after_dash_is_no_episode(self):
        self.assertKind("Synthetic.Show.S01E01-1080p", KIND_EPISODE, [1], [1])

    def test_implausible_episode_range_is_ambiguous(self):
        self.assertKind("Synthetic.Show.S01E05-02.720p", KIND_AMBIGUOUS, [], [])
        self.assertKind("Synthetic.Show.S01E01-900.720p", KIND_AMBIGUOUS, [], [])

    def test_seasons(self):
        self.assertKind("Synthetic.Show.S03.2160p.WEB", KIND_SEASON, [3], [])
        self.assertKind("Synthetic.Show.S03.COMPLETE.1080p", KIND_SEASON, [3], [])
        self.assertKind("Synthetic.Show.Stagione.2.1080p", KIND_SEASON, [2], [])
        self.assertKind("Synthetic Show Season 4 720p", KIND_SEASON, [4], [])

    def test_multi_seasons(self):
        self.assertKind("Synthetic.Show.S01-S03.1080p", KIND_SEASON, [1, 2, 3], [])
        self.assertKind("Synthetic.Show.S01-03.1080p", KIND_SEASON, [1, 2, 3], [])
        self.assertKind("Synthetic.Show.Stagione.1-2.720p", KIND_SEASON, [1, 2], [])

    def test_unclassifiable_names_are_not_movies(self):
        for name in (
            "Synthetic.Thing.1080p.WEB",
            "Synthetic.Daily.Show.2024.01.02.720p",
            "Synthetic.Collection.COMPLETE",
            "",
        ):
            with self.subTest(name):
                self.assertKind(name, KIND_UNKNOWN, [], [])

    def test_codec_and_resolution_tokens_are_no_markers(self):
        self.assertKind("Synthetic.Movie.2024.1920x1080.x264", KIND_MOVIE, [], [])

    def test_kind_is_set_on_parsed_rows(self):
        html = page(
            row(release_id="a", name="Synthetic.Movie.2024.1080p"),
            row(release_id="b", name="Synthetic.Show.S01E02E03.1080p"),
            row(release_id="c", name="Synthetic.Show.S01-S02.1080p"),
            row(release_id="d", name="Synthetic.Thing.1080p"),
        )
        releases = parse_release_page(html).releases
        self.assertEqual(
            [
                (KIND_MOVIE, None, None, [], []),
                (KIND_EPISODE, 1, 2, [1], [2, 3]),
                (KIND_SEASON, 1, None, [1, 2], []),
                (KIND_UNKNOWN, None, None, [], []),
            ],
            [(r.kind, r.season, r.episode, r.seasons, r.episodes) for r in releases],
        )


class ThSizeTests(unittest.TestCase):
    def test_decimal_comma_and_point(self):
        for text in ("1,5 GiB", "1.5 GiB", "1,5GiB", "1.5GiB"):
            with self.subTest(text):
                self.assertEqual(1536, only(page(row(size=text))).size_mb)

    def test_matches_native_quasarr_conversion(self):
        # convert_to_mb is Quasarr's reference: binary units, truncated MB
        for number in ("0.5", "1", "4.37", "23.47", "58.9", "99.99"):
            with self.subTest(number):
                expected = convert_to_mb({"size": number, "sizeunit": "GB"})
                for text in (f"{number} GiB", f"{number.replace('.', ',')} GiB"):
                    release = only(page(row(size=text)))
                    self.assertEqual(expected, release.size_mb)
                    self.assertEqual(expected * 1024 * 1024, release.size_bytes)

    def test_other_binary_units(self):
        cases = {"700 MiB": 700, "1 TiB": 1024 * 1024, "512 KiB": 0}
        for text, expected in cases.items():
            with self.subTest(text):
                self.assertEqual(expected, only(page(row(size=text))).size_mb)

    def test_missing_or_unreadable_size_is_none(self):
        # an empty cell was observed live: the size stays unknown, never guessed
        for size in (None, "", "   ", "n/d"):
            with self.subTest(size):
                release = only(page(row(size=size)))
                self.assertIsNone(release.size_mb)
                self.assertIsNone(release.size_bytes)


class ThDateTests(unittest.TestCase):
    def test_z_suffix_is_utc(self):
        self.assertEqual(
            datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc),
            parse_published("2026-07-01T12:00:00Z"),
        )
        self.assertEqual(
            datetime(2026, 7, 1, 12, 0, 0, 250000, tzinfo=timezone.utc),
            parse_published("2026-07-01T12:00:00.250Z"),
        )

    def test_offsets_are_converted_to_utc(self):
        cases = {
            "2026-03-29T01:30:00+01:00": datetime(
                2026, 3, 29, 0, 30, tzinfo=timezone.utc
            ),
            "2026-03-29T03:30:00+02:00": datetime(
                2026, 3, 29, 1, 30, tzinfo=timezone.utc
            ),
            "2026-12-31T23:30:00-04:00": datetime(
                2027, 1, 1, 3, 30, tzinfo=timezone.utc
            ),
        }
        for value, expected in cases.items():
            with self.subTest(value):
                self.assertEqual(expected, parse_published(value))

    def test_date_without_offset_counts_as_utc(self):
        self.assertEqual(
            datetime(2026, 7, 1, tzinfo=timezone.utc), parse_published("2026-07-01")
        )

    def test_invalid_or_missing_date_is_none(self):
        self.assertIsNone(parse_published("not a date"))
        self.assertIsNone(parse_published(""))
        self.assertIsNone(only(page(row(published=None))).published)
        self.assertIsNone(only(page(row(published="31/12/2026"))).published)


class ThLanguageTests(unittest.TestCase):
    def test_language_codes(self):
        self.assertEqual(["ITA", "ENG"], parse_languages("ITA, ENG"))
        self.assertEqual(["ITA", "ENG", "JPN"], parse_languages("ITA,ENG , JPN"))
        self.assertEqual(["ITA"], parse_languages("ITA, ITA"))
        self.assertEqual([], parse_languages(""))

    def test_languages_come_from_the_title_attribute(self):
        release = only(page(row(langs="ITA, ENG, JPN")))
        self.assertEqual(["ITA", "ENG", "JPN"], release.languages)


class ThPaginationTests(unittest.TestCase):
    def test_current_and_total_from_aria_label(self):
        result = parse_release_page(page(row(), pages=nav("Pagina 1 di 203")))
        self.assertEqual((1, 203), (result.current_page, result.total_pages))
        self.assertTrue(result.has_next_page)

    def test_last_page_has_no_next(self):
        result = parse_release_page(page(row(), pages=nav("Pagina 203 di 203")))
        self.assertEqual((203, 203), (result.current_page, result.total_pages))
        self.assertFalse(result.has_next_page)

    def test_missing_or_unreadable_label(self):
        for pages in (
            "",
            "<nav class='rl__pages'><a href='?p=2'>2</a></nav>",
            nav("Pagine"),
            nav("Pagina 0 di 5"),
            nav("Pagina 9 di 5"),
        ):
            with self.subTest(pages):
                result = parse_release_page(page(row(), pages=pages))
                self.assertEqual(
                    (None, None), (result.current_page, result.total_pages)
                )
                self.assertFalse(result.has_next_page)

    def test_fifty_rows_on_a_page(self):
        rows = [
            row(release_id=f"r{i}", name=f"Synthetic.Movie.{i}.2024") for i in range(50)
        ]
        result = parse_release_page(page(*rows, pages=nav("Pagina 2 di 203")))
        self.assertEqual(STATUS_OK, result.status)
        self.assertEqual(50, len(result.releases))
        self.assertEqual(2, result.current_page)


class ThPageStatusTests(unittest.TestCase):
    def test_ok(self):
        result = parse_release_page(page(row()))
        self.assertEqual(STATUS_OK, result.status)
        self.assertEqual((0, 0), (result.skipped_rows, result.row_errors))

    def test_empty_list(self):
        result = parse_release_page(page(pages=nav("Pagina 1 di 1")))
        self.assertEqual(STATUS_EMPTY, result.status)
        self.assertEqual([], result.releases)
        self.assertEqual((1, 1), (result.current_page, result.total_pages))

    def test_missing_list(self):
        for html in (None, "", "   ", "<html><body><p>Synthetic</p></body></html>"):
            with self.subTest(repr(html)):
                result = parse_release_page(html)
                self.assertEqual(STATUS_MISSING_LIST, result.status)
                self.assertEqual([], result.releases)

    def test_no_results_notice_without_list_is_empty(self):
        # observed shape of a search without results: search form, no list
        html = (
            "<html><body><main><form method='get' action='/releases'>"
            "<input name='q' type='search'></form>"
            "<div class='rl__empty'><p>Synthetic notice</p></div></main></body></html>"
        )
        result = parse_release_page(html)
        self.assertEqual(STATUS_EMPTY, result.status)
        self.assertEqual([], result.releases)

    def test_no_results_notice_does_not_hide_a_list(self):
        html = page(row()).replace("</body>", "<p class='rl__empty'>x</p></body>")
        self.assertEqual(STATUS_OK, parse_release_page(html).status)

    def test_rows_present_but_none_readable_is_an_error(self):
        html = page(row(release_id=None), row(release_id="x", name=None))
        result = parse_release_page(html)
        self.assertEqual(STATUS_ERROR, result.status)
        self.assertEqual(2, result.skipped_rows)

    def test_failing_row_is_counted_and_the_rest_kept(self):
        html = page(
            row(release_id="bad", size="1 GiB"), row(release_id="good", size="2 GiB")
        )
        real_parse_size = th_metadata.parse_size

        def flaky(text):
            if text.startswith("1 "):
                raise ValueError("synthetic")
            return real_parse_size(text)

        with patch.object(th_metadata, "parse_size", side_effect=flaky):
            result = parse_release_page(html)

        self.assertEqual(STATUS_OK, result.status)
        self.assertEqual(["good"], [r.release_id for r in result.releases])
        self.assertEqual(1, result.row_errors)

    def test_every_row_failing_is_an_error(self):
        with patch.object(th_metadata, "parse_size", side_effect=ValueError("x")):
            result = parse_release_page(page(row(release_id="a"), row(release_id="b")))
        self.assertEqual(STATUS_ERROR, result.status)
        self.assertEqual(2, result.row_errors)

    def test_document_failure_is_an_error(self):
        with patch.object(th_metadata, "BeautifulSoup", side_effect=RuntimeError("x")):
            result = parse_release_page(page(row()))
        self.assertEqual(STATUS_ERROR, result.status)
        self.assertEqual([], result.releases)


class ThRobustnessTests(unittest.TestCase):
    def test_duplicate_release_ids_count_once(self):
        html = page(
            row(release_id="dup", name="Synthetic.First.2024"),
            row(release_id="dup", name="Synthetic.Second.2024"),
            row(release_id="other", name="Synthetic.Third.2024"),
        )
        result = parse_release_page(html)
        self.assertEqual(["dup", "other"], [r.release_id for r in result.releases])
        self.assertEqual("Synthetic.First.2024", result.releases[0].name)
        self.assertEqual((1, 0), (result.duplicates, result.skipped_rows))

    def test_shared_media_id_keeps_both_releases(self):
        html = page(
            row(release_id="a", media_id="m"), row(release_id="b", media_id="m")
        )
        self.assertEqual(2, len(parse_release_page(html).releases))

    def test_rows_without_id_or_name_are_skipped(self):
        html = page(
            row(release_id=None),
            row(release_id=""),
            row(release_id="noname", name=None),
            row(release_id="ok"),
        )
        result = parse_release_page(html)
        self.assertEqual(["ok"], [r.release_id for r in result.releases])
        self.assertEqual(3, result.skipped_rows)

    def test_optional_fields_missing(self):
        html = page(
            row(
                media_id=None,
                title=None,
                published=None,
                specs=None,
                audio=None,
                disc=None,
                bitrate=None,
                langs=None,
                size=None,
                name="Synthetic.Bare.Release",
            )
        )
        release = only(html)
        self.assertEqual("Synthetic.Bare.Release", release.name)
        for attr in (
            "media_id",
            "title",
            "published",
            "resolution",
            "codec",
            "audio",
            "release_type",
            "bitrate",
            "size_mb",
            "season",
            "episode",
        ):
            self.assertIsNone(getattr(release, attr), attr)
        self.assertEqual([], release.languages)
        self.assertEqual([], release.dynamic_range)
        self.assertEqual(KIND_UNKNOWN, release.kind)

    def test_malformed_html_still_yields_readable_rows(self):
        html = (
            "<html><body><ol class='rl__list'>"
            "<li class='rl-row' data-release-id='m1'>"
            "<span class='rl-row__name' title='Synthetic.Broken.2024.720p'>x"
            "<div class='rl-row__specs'><span>4K<span>x264"
            "<span class='rl-cell--size'>1,5 GiB"
            "<li class='rl-row' data-release-id='m2'>"
            "<span class='rl-row__name'>Synthetic.Next.2024</span></li>"
        )
        result = parse_release_page(html)
        self.assertEqual(STATUS_OK, result.status)
        self.assertEqual(["m1", "m2"], [r.release_id for r in result.releases])
        self.assertEqual("Synthetic.Broken.2024.720p", result.releases[0].name)

    def test_rows_outside_the_list_are_ignored(self):
        html = page(row(release_id="in")) + row(release_id="out")
        self.assertEqual(
            ["in"], [r.release_id for r in parse_release_page(html).releases]
        )


class ThIsolationTests(unittest.TestCase):
    def test_parser_registers_no_source_template(self):
        from quasarr.search.sources.templates import get_template_keys

        self.assertNotIn("th", get_template_keys())
        self.assertNotIn("th_metadata", get_template_keys())
        self.assertFalse(hasattr(th_metadata, "TEMPLATE"))

    def test_parser_makes_no_requests(self):
        with patch("requests.Session.request", side_effect=AssertionError("network")):
            parse_release_page(page(row(), pages=nav("Pagina 1 di 2")))


if __name__ == "__main__":
    unittest.main()
