# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Reads release metadata from TH's release list pages.

Kept outside ``templates`` so it registers no source: TH has no search yet.
It only reads markup it is given and never requests anything.
"""

import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from quasarr.providers.log import debug
from quasarr.search.sources.helpers.custom_source import parse_size

LIST_SELECTOR = "ol.rl__list"
ROW_SELECTOR = "li.rl-row"
PAGES_SELECTOR = "nav.rl__pages"
# observed on a search without results: no list, only this notice
EMPTY_SELECTOR = ".rl__empty"

# the list exists and holds readable releases
STATUS_OK = "ok"
# the list exists without rows, or the no-results notice replaces it
STATUS_EMPTY = "empty"
# no list markup: a changed layout or a different page, not "no results"
STATUS_MISSING_LIST = "missing_list"
# the page or every row in its list could not be read
STATUS_ERROR = "error"
# the list holds elements, but none is a known release row: a changed layout
STATUS_UNRECOGNIZED = "unrecognized"

# what a release is known to hold. A season release on TH can be an aggregate
# that grows as episodes appear; its detail page shows published and total
# episodes and whether the season is complete, which list rows do not carry.
# Until those values are read from verified markup, a season stays unverified.
AVAILABILITY_EPISODES = "episodes"  # the name itself names its episodes
AVAILABILITY_IN_PROGRESS = "in_progress"
AVAILABILITY_COMPLETE = "complete"
AVAILABILITY_UNVERIFIED = "unverified"


def season_availability(published=None, total=None, status=None):
    """In progress, complete or unverified, from already verified season values.

    ``published`` and ``total`` are episode counts (8 and 10 for "8/10");
    ``status`` is AVAILABILITY_IN_PROGRESS or AVAILABILITY_COMPLETE. Missing,
    malformed or contradicting values never upgrade a season: it stays
    unverified rather than being guessed complete.
    """
    counts = None
    if published is not None or total is not None:
        valid = (
            type(published) is int  # noqa: E721
            and type(total) is int  # noqa: E721
            and 0 <= published <= total
            and total >= 1
        )
        if not valid:
            return AVAILABILITY_UNVERIFIED
        counts = (published, total)
    if status == AVAILABILITY_COMPLETE:
        complete = counts is None or counts[0] == counts[1]
        return AVAILABILITY_COMPLETE if complete else AVAILABILITY_UNVERIFIED
    if status == AVAILABILITY_IN_PROGRESS:
        open_season = counts is None or counts[0] < counts[1]
        return AVAILABILITY_IN_PROGRESS if open_season else AVAILABILITY_UNVERIFIED
    if status is None and counts is not None:
        return (
            AVAILABILITY_COMPLETE
            if counts[0] == counts[1]
            else AVAILABILITY_IN_PROGRESS
        )
    return AVAILABILITY_UNVERIFIED


KIND_MOVIE = "movie"
KIND_EPISODE = "episode"
KIND_SEASON = "season"
KIND_UNKNOWN = "unknown"
# numbering that cannot be one season and its episodes: never matched
KIND_AMBIGUOUS = "ambiguous"

_NO_WORD = r"(?<![A-Za-z0-9])"
_END_WORD = r"(?![A-Za-z0-9])"

_RESOLUTION = re.compile(rf"{_NO_WORD}(\d{{3,4}})p{_END_WORD}", re.I)
_RESOLUTION_2160 = re.compile(rf"{_NO_WORD}(?:4K|UHD){_END_WORD}", re.I)
_CODEC = re.compile(
    r"\b(x\.?26[45]|h\.?26[45]|hevc|avc|av1|vc-?1|mpeg-?2|xvid|divx)\b", re.I
)
# HDR10+, HDR10 and HDR exclude each other per occurrence
_DYNAMIC_RANGES = (
    ("DV", re.compile(rf"{_NO_WORD}(?:DV|DoVi|Dolby[ ._-]?Vision){_END_WORD}", re.I)),
    ("HDR10+", re.compile(rf"{_NO_WORD}HDR10(?:\+|Plus)(?![A-Za-z0-9+])", re.I)),
    ("HDR10", re.compile(rf"{_NO_WORD}HDR10(?![A-Za-z0-9+])", re.I)),
    ("HDR", re.compile(rf"{_NO_WORD}HDR(?![A-Za-z0-9+])", re.I)),
    ("HLG", re.compile(rf"{_NO_WORD}HLG{_END_WORD}", re.I)),
)

# Numbering only counts as a whole token: "1x02abc" or "S01E02abc" is none.
# S01E01, S01.E03, S01E01E02, S01E01-E03, S01E01-03
_EPISODE = re.compile(
    rf"{_NO_WORD}S(\d{{1,3}})[ ._-]?E(\d{{1,4}})((?:[ ._-]?E\d{{1,4}}|-\d{{1,4}})*){_END_WORD}",
    re.I,
)
_EPISODE_TAIL = re.compile(r"(-)?E?(\d{1,4})", re.I)
# 1x02, 1x02-03
_CROSS_EPISODE = re.compile(
    rf"{_NO_WORD}(\d{{1,2}})x(\d{{2,3}})(?:-(\d{{2,3}}))?{_END_WORD}", re.I
)
# S01-S03, S01-03
_SEASON_RANGE = re.compile(
    rf"{_NO_WORD}S(\d{{1,3}})[ ._]?-[ ._]?S?(\d{{1,3}}){_END_WORD}", re.I
)
_SEASON = re.compile(rf"{_NO_WORD}S(\d{{1,3}}){_END_WORD}", re.I)
_SEASON_WORD = re.compile(
    rf"{_NO_WORD}(?:Stagione|Season)[ ._-]?(\d{{1,3}})(?:[ ._]?-[ ._]?(\d{{1,3}}))?{_END_WORD}",
    re.I,
)
# What may directly follow a token when its optional part did not read, as in
# "S01E02-E03abc" or "Stagione.2-3000": the token is broken, not shorter.
# "-720p" or "-1080p" after a token is a resolution, not a continuation.
_MORE_EPISODES = re.compile(r"[ ._-]?E\d|-E?\d+(?![\dpi])", re.I)
_MORE_SEASONS = re.compile(r"[ ._-]?E\d|[ ._]?-[ ._]?S?\d+(?![\dpi])", re.I)
# date-numbered episodes look like a year: leave them unclassified
_AIR_DATE = re.compile(r"(?<!\d)(?:19|20)\d{2}[ ._-]\d{2}[ ._-]\d{2}(?!\d)")
_YEAR = re.compile(r"(?<![A-Za-z0-9])(?:19|20)\d{2}(?![A-Za-z0-9])")
# a range wider than this is a misread, not a pack
_MAX_RANGE = 100

_LANGUAGE_SEPARATORS = re.compile(r"\s*[,/|;]\s*")
# far beyond any real list; longer numbers are a misread
MAX_PAGE_NUMBER = 100000
_PAGE_LABEL = re.compile(r"(?<!\d)(\d{1,6})\s*(?:di|of|/)\s*(\d{1,6})(?!\d)", re.I)


@dataclass
class ThRelease:
    release_id: str
    media_id: str | None
    name: str
    title: str | None = None
    published: datetime | None = None
    resolution: str | None = None
    dynamic_range: list[str] = field(default_factory=list)
    codec: str | None = None
    audio: str | None = None
    release_type: str | None = None
    bitrate: str | None = None
    languages: list[str] = field(default_factory=list)
    size_mb: int | None = None
    kind: str = KIND_UNKNOWN
    seasons: list[int] = field(default_factory=list)
    episodes: list[int] = field(default_factory=list)
    # path of the content page the row's meta link points to, e.g. /catalogo/12
    media_path: str | None = None

    @property
    def season(self):
        return self.seasons[0] if self.seasons else None

    @property
    def episode(self):
        return self.episodes[0] if self.episodes else None

    @property
    def size_bytes(self):
        """Size as Quasarr's release payload carries it (MiB-based, like size_mb)."""
        return None if self.size_mb is None else self.size_mb * 1024 * 1024


@dataclass
class ThReleasePage:
    status: str
    releases: list[ThRelease] = field(default_factory=list)
    current_page: int | None = None
    total_pages: int | None = None
    # rows without release ID or name
    skipped_rows: int = 0
    # rows that repeat a release ID of this page; the first one is kept
    duplicates: int = 0
    row_errors: int = 0

    @property
    def has_next_page(self):
        if self.current_page is None or self.total_pages is None:
            return False
        return self.current_page < self.total_pages


def _text(node):
    return node.get_text(" ", strip=True) if node else ""


def _attr_or_text(node, attr="title"):
    """The node's attribute when set, which holds the untruncated value."""
    if not node:
        return ""
    value = (node.get(attr) or "").strip()
    return value or _text(node)


def _clean(value):
    value = (value or "").strip()
    return value or None


def _span(first, last):
    """Numbers from first to last, or None for a reversed or implausible range."""
    first, last = int(first), int(last)
    if first <= last <= first + _MAX_RANGE:
        return list(range(first, last + 1))
    return None


# observed scheme of the meta link in release rows: the content page
_MEDIA_PATH = re.compile(r"^/catalogo/\d{1,12}$")


_META_CHARSET = re.compile(
    rb"""<meta[^>]+charset\s*=\s*["']?([A-Za-z0-9_-]{1,40})""", re.I
)


def response_html(response):
    """A TH page as text in the charset the page declares, UTF-8 otherwise.

    Without a charset in Content-Type, requests decodes text/html as
    ISO-8859-1, which garbles every non-ASCII character of a UTF-8 page.
    """
    content = getattr(response, "content", None)
    headers = getattr(response, "headers", None) or {}
    if (
        not isinstance(content, bytes)
        or "charset=" in str(headers.get("Content-Type", "")).lower()
    ):
        return response.text
    declared = _META_CHARSET.search(content[:4096])
    for charset in ((declared.group(1).decode("ascii"),) if declared else ()) + (
        "utf-8",
    ):
        try:
            return content.decode(charset)
        except (LookupError, UnicodeDecodeError):
            continue
    return response.text


def parse_media_path(href):
    """The content page path of a meta link, or None for any other address."""
    try:
        parts = urlsplit((href or "").strip())
    except ValueError:
        return None
    if parts.scheme not in ("", "https") or parts.query or parts.fragment:
        return None
    return parts.path if _MEDIA_PATH.match(parts.path) else None


def parse_published(value):
    """An ISO 8601 timestamp as an aware UTC datetime; naive values count as UTC."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(value)
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        # an unreadable or out-of-range date only loses the date, not the row
        return None


def parse_languages(value):
    languages = []
    for part in _LANGUAGE_SEPARATORS.split(value or ""):
        part = part.strip()
        if part and part not in languages:
            languages.append(part)
    return languages


def parse_resolution(text):
    """Resolution as "<lines>p"; 4K and UHD are 2160p."""
    text = text or ""
    if match := _RESOLUTION.search(text):
        return f"{int(match.group(1))}p"
    if _RESOLUTION_2160.search(text):
        return "2160p"
    return None


def parse_dynamic_range(text):
    """HDR formats named in the text, kept apart from the resolution."""
    # each pattern refuses the longer names, so "HDR10+" never also reads as HDR
    return [label for label, pattern in _DYNAMIC_RANGES if pattern.search(text or "")]


def _episode_numbers(first, tail):
    """Episodes of one S/E group, or None when a range in it is implausible."""
    episodes = [int(first)]
    for dash, number in _EPISODE_TAIL.findall(tail or ""):
        if dash:
            span = _span(episodes[-1], number)
            if span is None:
                return None
            episodes.extend(n for n in span[1:] if n not in episodes)
        elif int(number) not in episodes:
            episodes.append(int(number))
    return episodes


def _numbering_groups(name):
    """Each numbering token as (seasons, episodes); None marks an implausible one."""
    found = []
    taken = []

    def free(match):
        return all(match.end() <= a or match.start() >= b for a, b in taken)

    patterns = (
        (
            _EPISODE,
            _MORE_EPISODES,
            lambda m: ([int(m[1])], _episode_numbers(m[2], m[3])),
        ),
        (
            _CROSS_EPISODE,
            _MORE_EPISODES,
            lambda m: ([int(m[1])], _span(m[2], m[3] or m[2])),
        ),
        (_SEASON_RANGE, _MORE_SEASONS, lambda m: (_span(m[1], m[2]), [])),
        (_SEASON_WORD, _MORE_SEASONS, lambda m: (_span(m[1], m[2] or m[1]), [])),
        (_SEASON, _MORE_SEASONS, lambda m: ([int(m[1])], [])),
    )
    for pattern, continuation, read in patterns:
        for match in pattern.finditer(name):
            if not free(match):
                continue
            taken.append(match.span())
            if continuation.match(name, match.end()):
                found.append((match.start(), None))
                continue
            seasons, episodes = read(match)
            found.append(
                (
                    match.start(),
                    None
                    if seasons is None or episodes is None
                    else (seasons, episodes),
                )
            )
    return [group for _, group in sorted(found, key=lambda item: item[0])]


def classify(name):
    """Kind, seasons and episodes from a release name.

    Only whole numbering tokens count. Several tokens must name one season
    (their episodes are merged); tokens naming different seasons, or a
    reversed or implausible range, make the name ambiguous. Names without
    numbering are movies only with a year and no air date; anything else
    stays unknown.
    """
    name = name or ""
    groups = _numbering_groups(name)
    if groups:
        if any(group is None for group in groups):
            return KIND_AMBIGUOUS, [], []
        seasons = groups[0][0]
        if any(group_seasons != seasons for group_seasons, _ in groups):
            return KIND_AMBIGUOUS, [], []
        episodes = []
        for _, group_episodes in groups:
            episodes.extend(e for e in group_episodes if e not in episodes)
        if episodes:
            if len(seasons) != 1:
                return KIND_AMBIGUOUS, [], []
            return KIND_EPISODE, list(seasons), episodes
        return KIND_SEASON, list(seasons), []
    if _AIR_DATE.search(name):
        return KIND_UNKNOWN, [], []
    if _YEAR.search(name):
        return KIND_MOVIE, [], []
    return KIND_UNKNOWN, [], []


def _specs(row, name):
    """Resolution, dynamic range and codec from the specs, whose classes vary."""
    specs = row.select_one(".rl-row__specs")
    tokens = [_text(node) for node in specs.find_all(True)] if specs else []
    tokens.append(_text(specs))

    resolution = codec = None
    for token in tokens:
        resolution = resolution or parse_resolution(token)
        if not codec and (match := _CODEC.search(token)):
            codec = match.group(1)
    resolution = resolution or parse_resolution(name)

    dynamic_range = parse_dynamic_range(_text(specs)) or parse_dynamic_range(name)
    return resolution, dynamic_range, codec


def _parse_row(row):
    release_id = _clean(row.get("data-release-id"))
    if not release_id:
        return None
    name = _clean(_attr_or_text(row.select_one(".rl-row__name")))
    if not name:
        return None

    kind, seasons, episodes = classify(name)
    resolution, dynamic_range, codec = _specs(row, name)
    time_node = row.select_one("time[datetime]")
    size_text = _text(row.select_one(".rl-cell--size"))

    return ThRelease(
        release_id=release_id,
        media_id=_clean(row.get("data-media-id")),
        name=name,
        title=_clean(_text(row.select_one(".rl-row__meta a"))),
        published=parse_published(time_node["datetime"]) if time_node else None,
        resolution=resolution,
        dynamic_range=dynamic_range,
        codec=codec,
        audio=_clean(_attr_or_text(row.select_one(".rl-cell--audio"))),
        release_type=_clean(_text(row.select_one(".rl-tag--disc"))),
        bitrate=_clean(_text(row.select_one(".rl-bitrate"))),
        languages=parse_languages(_attr_or_text(row.select_one(".rl-cell--langs"))),
        size_mb=parse_size(size_text) if size_text else None,
        media_path=parse_media_path(
            (row.select_one(".rl-row__meta a[href]") or {}).get("href")
        ),
        kind=kind,
        seasons=seasons,
        episodes=episodes,
    )


def parse_pagination(soup):
    """Current and total page from the pagination's label, e.g. "Pagina 1 di 203"."""
    nav = soup.select_one(PAGES_SELECTOR)
    match = _PAGE_LABEL.search((nav.get("aria-label") or "") if nav else "")
    if not match:
        return None, None
    current, total = int(match.group(1)), int(match.group(2))
    if not 1 <= current <= total <= MAX_PAGE_NUMBER:
        return None, None
    return current, total


def parse_release_page(html):
    """Every readable release of a TH list page; each release ID counts once."""
    try:
        soup = BeautifulSoup(html or "", "html.parser")
        release_list = soup.select_one(LIST_SELECTOR)
        current_page, total_pages = parse_pagination(soup)
        rows = release_list.select(ROW_SELECTOR) if release_list else []
        empty_notice = (
            release_list is None and soup.select_one(EMPTY_SELECTOR) is not None
        )
    except Exception as e:
        debug(f"Could not parse TH release page: {type(e).__name__}")
        return ThReleasePage(status=STATUS_ERROR)

    page = ThReleasePage(
        status=STATUS_MISSING_LIST,
        current_page=current_page,
        total_pages=total_pages,
    )
    if release_list is None:
        if empty_notice:
            page.status = STATUS_EMPTY
        return page
    if not rows:
        # an observed empty list has no elements; anything else is a new layout
        has_children = release_list.find(True) is not None
        page.status = STATUS_UNRECOGNIZED if has_children else STATUS_EMPTY
        return page

    seen = set()
    for row in rows:
        try:
            release = _parse_row(row)
        except Exception as e:
            page.row_errors += 1
            debug(f"Could not read a TH release row: {type(e).__name__}")
            continue
        if release is None:
            page.skipped_rows += 1
            debug("Skipped a TH release row without ID or name")
            continue
        if release.release_id in seen:
            page.duplicates += 1
            debug("Skipped a duplicate TH release row")
            continue
        seen.add(release.release_id)
        page.releases.append(release)

    page.status = STATUS_OK if page.releases else STATUS_ERROR
    return page
