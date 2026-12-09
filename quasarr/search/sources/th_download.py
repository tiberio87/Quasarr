# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH downloads: the links TH shows the user's own account, nothing more.

TH shows a release's file links only after the user thanked it on the site.
Quasarr never thanks: it reads the content page with the TH session (GET only)
and hands over the links already visible for the requested release. When none
are, the package waits in Quasarr's protected queue until the user has thanked
the release on TH in the browser and asks for a retry.

Downloads are off unless switched on (one switch, for content the user has
the right to download).

Markup, from sanitized live captures of a thanked and an unthanked release:

- every version of a content page is an ``article.rel-panel`` holding its own
  version section (whose heading names the quality) and its link block; the
  list's release is the one panel whose ``data-version-key`` contains the
  release name the list shows (compared without punctuation or case). The
  list's release ID does not appear on the content page;
- an unthanked panel shows the thanks button (``button[data-thanks]``) instead
  of links; it is never pressed;
- a thanked panel lists the files per hoster card (``section.hl-card``) in
  ``ol.hl-list``, with the archive password on ``div.hl``;
- ``a.ph-host`` and ``a.hl-premium`` advertise hoster accounts: never files.

Series pages differ: one ``article.rel-panel`` holds a ``div.rel-season`` per
version (``data-season-panel``, with a version tab ``button[data-season-tab]``
of the same index), each with its own thanks gate or link block; the version
key is empty and no release name or ID appears on the page. A release then
belongs to the one version whose own heading and tab state the release's
resolution, and its codec when several state that resolution; anything less
than exactly one such version is no association. A thanked version's files
name their episodes (``S04E02``), several archive parts each, repeated per
mirror: only those names confirm an episode, never a published count.

A panel whose version or file names contradict the grabbed release's quality
is refused rather than sent.
"""

import re
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests
from bs4 import BeautifulSoup

from quasarr.constants import DOWNLOAD_REQUEST_TIMEOUT_SECONDS
from quasarr.downloads.mirror_filters import normalize_mirror_token
from quasarr.downloads.sources.helpers.abstract_source import AbstractDownloadSource
from quasarr.providers.log import debug, info
from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_metadata
from quasarr.search.sources.th_seasons import _episode_size

hostname = "th"
# label of the waiting link in the protected queue; never a hoster name
MANUAL_MIRROR = "th"
PANEL = "article.rel-panel"
VERSION_HEADING = "section.vm header.vm-head h3"
THANKS_GATE = "button[data-thanks], div.ll"
LINK_BOX = "div.rel-links div.hl, div.hl[data-hl]"
SERIES_LINK_BOX = "div.hl[data-hl]"
SEASON_PANEL = "div.rel-season[data-season-panel]"
SEASON_TAB = "button[data-season-tab]"
VERSION_SIZE = "section.vm header.vm-head span.vm-size"
HOSTER_CARD = "section.hl-card"
HOSTER_NAME = ".hl-card__name"
FILE_LINK = "ol.hl-list li a[href]"
# account advertisements next to the files: never file links
PROMOTION = ("ph-host", "hl-premium")
_QUALITY = re.compile(r"(?<![0-9a-z])(\d{3,4})p(?![0-9a-z])", re.I)
_FRAGMENT = "release-"
_RELEASE_ID = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


class DownloadsDisabledError(Exception):
    """TH downloads are switched off (TH section, downloads_enabled)."""


def downloads_enabled(shared_state):
    return (
        shared_state.values["config"](hostname.upper()).get("downloads_enabled") is True
    )


# one content page read: login, renewal and redirects included
DEADLINE_SECONDS = 3 * DOWNLOAD_REQUEST_TIMEOUT_SECONDS

THANKS_NOTICE = (
    "Thank this release on TH yourself (Source link). Quasarr then finds the "
    "links by itself and sends them to JDownloader."
)

STATE_READY = "ready"
# the release is on the page without visible links: thank it on TH, then retry
STATE_WAITING = "waiting"
# the release is not on its content page, or only TH-internal links are shown
STATE_UNRECOGNIZED = "unrecognized"
# TH answers that the content page does not exist
STATE_GONE = "gone"


@dataclass
class ThLinks:
    state: str
    links: list = field(default_factory=list)
    reason: str = ""
    internal_links: int = 0
    password: str | None = None
    version: str | None = None
    # the page contradicts the grabbed release: a retry cannot fix it
    mismatch: bool = False
    # bytes per episode, as the version's own header states it
    episode_size: int | None = None

    @property
    def episodes(self):
        """(season, episode) pairs the visible file names confirm."""
        return sorted({e for link in self.links for e in file_episodes(link[0])})


def release_url(host, media_path, release_id, episode=None):
    """The address a TH release is grabbed with: its content page, release in the fragment.

    The fragment is never sent to TH; it only tells Quasarr which release to
    read and, for one confirmed episode of a season release, which episode
    (``(season, episode)``) to take from it.
    """
    media_path = th_metadata.parse_media_path(media_path)
    release_id = str(release_id or "")
    if not media_path or not _RELEASE_ID.match(release_id) or ":" in release_id:
        raise ValueError("Not a TH release")
    if episode is not None:
        release_id += ":S{:02d}E{:02d}".format(*episode)
    return f"https://{host}{media_path}#{_FRAGMENT}{release_id}"


_EPISODE_SUFFIX = re.compile(r"^(.+):S(\d{2,3})E(\d{2,4})$")


def split_release_id(release_id):
    """(list release ID, (season, episode) or None) of a grab's release ID."""
    match = _EPISODE_SUFFIX.match(release_id or "")
    if match:
        return match.group(1), (int(match.group(2)), int(match.group(3)))
    return release_id, None


# S04E02, S04E01E02, S04E01-E03, S04E01-03 as whole tokens of a file name
_FILE_EPISODES = re.compile(
    r"(?<![A-Za-z0-9])S(\d{1,2})[ ._-]?((?:E\d{1,3})(?:(?:[ ._-]?E|-E?)\d{1,3})*)(?![A-Za-z0-9])",
    re.I,
)


def file_episodes(url):
    """(season, episode) pairs a file link's name states; archive parts add none."""
    try:
        name = urlsplit(url).path.rsplit("/", 1)[-1]
    except ValueError:
        return set()
    found = set()
    for match in _FILE_EPISODES.finditer(name):
        season, tail = int(match.group(1)), match.group(2)
        numbers = [int(n) for n in re.findall(r"\d{1,3}", tail)]
        if re.search(r"-E?\d", tail) and len(numbers) == 2 and numbers[0] < numbers[1]:
            numbers = list(range(numbers[0], numbers[1] + 1))
        found.update((season, n) for n in numbers)
    return found


def parse_release_url(url, host):
    """(content page URL, release ID) of a release address on ``host``, else None."""
    try:
        th_session._check_url(url, host)
        parts = urlsplit(url)
    except (th_session.OriginError, ValueError):
        return None
    media_path = th_metadata.parse_media_path(parts.path)
    release_id = parts.fragment[len(_FRAGMENT) :]
    if (
        not media_path
        or parts.query
        or not parts.fragment.startswith(_FRAGMENT)
        or not _RELEASE_ID.match(release_id)
    ):
        return None
    return f"https://{host}{media_path}", release_id


def _normalized(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


_CODEC_FAMILIES = {"x264": "h264", "h264": "h264", "avc": "h264"}
_CODEC_FAMILIES.update({"x265": "h265", "h265": "h265", "hevc": "h265"})


def _codecs(text):
    """Codec families a text states: H.264/x264/AVC as h264, H.265/x265/HEVC as h265."""
    return {
        _CODEC_FAMILIES.get(re.sub(r"[.\s]", "", m.lower()), m.lower())
        for m in th_metadata._CODEC.findall(text or "")
    }


def _stated_resolutions(text):
    """Every resolution a text states; 4K and UHD count as 2160p."""
    found = _qualities(text)
    if th_metadata._RESOLUTION_2160.search(text or ""):
        found.add("2160p")
    return found


def _season_panel_text(soup, panel):
    """What a series version states about itself: its heading and its tab."""
    heading = panel.select_one(VERSION_HEADING)
    tab = soup.select_one(
        f'{SEASON_TAB}[data-season-tab="{panel.get("data-season-panel")}"]'
    )
    return " ".join(
        node.get_text(" ", strip=True) for node in (heading, tab) if node is not None
    )


def _season_panel_of(soup, release_name):
    """The one series version that states the release's resolution (and codec)."""
    panels = soup.select(SEASON_PANEL)
    resolution = th_metadata.parse_resolution(release_name)
    if not panels or not resolution:
        return None
    stated = [(p, _season_panel_text(soup, p)) for p in panels]
    resolutions = [_stated_resolutions(text) for _p, text in stated]
    # a version stating no resolution, or several, could be any release's
    if any(len(r) != 1 for r in resolutions):
        return None
    found = [
        (p, text)
        for (p, text), r in zip(stated, resolutions, strict=True)
        if r == {resolution}
    ]
    if len(found) > 1:
        codecs = _codecs(release_name)
        if len(codecs) != 1:
            return None
        if any(len(_codecs(text)) != 1 for _p, text in found):
            return None
        found = [(p, text) for p, text in found if _codecs(text) == codecs]
    return found[0][0] if len(found) == 1 else None


def _panel_of(soup, release_name):
    """The one version panel of a release, else None.

    Movies: the panel whose version key contains the release name. Series
    (empty keys): see _season_panel_of.
    """
    name = _normalized(re.sub(r"\.(mkv|mp4|avi)$", "", release_name or "", flags=re.I))
    if len(name) < 8:
        return None
    found = [
        panel
        for panel in soup.select(PANEL)
        if name in _normalized(panel.get("data-version-key"))
    ]
    if found:
        return found[0] if len(found) == 1 else None
    return _season_panel_of(soup, release_name)


def _qualities(text):
    return {f"{int(q)}p" for q in _QUALITY.findall(text or "")}


def extract_links(html, release_name, host, quality=None, episode=None):
    """The visible file links of one release, named as TH's list names it.

    ``quality`` ("1080p") is the grabbed release's; a panel of another quality,
    or file names of another quality, are refused. ``episode`` ((season,
    episode)) keeps only the files naming that episode, every part and mirror.
    """
    soup = BeautifulSoup(html or "", "html.parser")
    panel = _panel_of(soup, release_name)
    if panel is None:
        return ThLinks(STATE_UNRECOGNIZED, reason="Release not found on its TH page")
    heading = panel.select_one(VERSION_HEADING)
    version = (
        th_metadata.parse_resolution(heading.get_text(" ", strip=True))
        if heading
        else None
    )
    if quality and version and quality != version:
        return ThLinks(
            STATE_UNRECOGNIZED,
            reason=f"The TH panel of this release is {version}, not {quality}",
            version=version,
            mismatch=True,
        )
    if panel.select_one(THANKS_GATE) is not None:
        return ThLinks(
            STATE_WAITING,
            reason="Links are locked: thank the release on TH, then retry",
            version=version,
        )

    box = panel.select_one(LINK_BOX)
    password = ((box.get("data-hl-password") or "").strip() or None) if box else None
    expected = quality or version
    size = panel.select_one(VERSION_SIZE)
    episode_size = _episode_size(size.get_text(" ", strip=True)) if size else None
    links, internal = [], 0
    # movies keep their cards in div.rel-links; a series version's link block
    # sits in its episode list instead
    cards = panel.select(f"div.rel-links {HOSTER_CARD}") or panel.select(
        f"{SERIES_LINK_BOX} {HOSTER_CARD}"
    )
    for card in cards:
        name = card.select_one(HOSTER_NAME)
        mirror = name.get_text(" ", strip=True) if name else ""
        for anchor in card.select(FILE_LINK):
            if any(c in PROMOTION for c in anchor.get("class", [])):
                continue
            href = (anchor.get("href") or "").strip()
            try:
                parts = urlsplit(href)
            except ValueError:
                continue
            target = (parts.hostname or "").lower()
            if parts.scheme not in ("http", "https") or not target:
                internal += bool(href and not href.startswith(("#", "javascript:")))
                continue
            if target == host or target.endswith("." + host):
                internal += 1
                continue
            named = _qualities(parts.path)
            if expected and named and named != {expected}:
                return ThLinks(
                    STATE_UNRECOGNIZED,
                    reason=f"TH lists files of another quality under {expected}",
                    version=version,
                    mismatch=True,
                )
            if any(link[0] == href for link in links):
                continue
            if episode is not None and episode not in file_episodes(href):
                continue
            links.append(
                [href, mirror.lower() or normalize_mirror_token(href) or "direct"]
            )

    if links:
        return ThLinks(
            STATE_READY,
            links,
            internal_links=internal,
            password=password,
            version=version,
            episode_size=episode_size,
        )
    if episode is not None and cards:
        # the version is unlocked but no file names this episode
        return ThLinks(
            STATE_UNRECOGNIZED,
            reason="TH lists no files of S{:02d}E{:02d} for this release".format(
                *episode
            ),
            version=version,
            mismatch=True,
        )
    if internal:
        return ThLinks(
            STATE_UNRECOGNIZED,
            reason="TH shows only links on its own site, which Quasarr does not follow",
            internal_links=internal,
            version=version,
        )
    return ThLinks(
        STATE_WAITING,
        reason="No links visible yet: thank the release on TH, then retry",
        version=version,
    )


def read_release_links(shared_state, url, title, deadline=None, quality=None):
    """GET the release's content page with the TH session and read its links."""
    if not downloads_enabled(shared_state):
        raise DownloadsDisabledError("TH downloads are disabled")
    host = th_session.canonical_host(
        shared_state.values["config"]("Hostnames").get(hostname)
    )
    target = parse_release_url(url, host) if host else None
    if not target:
        raise ValueError("Not a TH release address")
    page_url, release_id = target
    _list_id, episode = split_release_id(release_id)
    if deadline is None:
        deadline = time.monotonic() + DEADLINE_SECONDS
    try:
        response = th_session.fetch_via_requests_session(
            shared_state,
            "GET",
            page_url,
            timeout=DOWNLOAD_REQUEST_TIMEOUT_SECONDS,
            deadline=deadline,
        )
    except requests.HTTPError as e:
        # the session raises on HTTP errors; only a missing page is final
        status = getattr(e.response, "status_code", None)
        if status in (404, 410):
            return ThLinks(STATE_GONE, reason=f"TH answered {status}")
        raise
    if response.status_code in (404, 410):
        return ThLinks(STATE_GONE, reason=f"TH answered {response.status_code}")
    response.raise_for_status()
    result = extract_links(
        th_metadata.response_html(response), title, host, quality, episode
    )
    debug(f"TH release links: {result.state}, {len(result.links)} visible")
    return result


# a content page read for confirmed episodes is kept this long (seconds), so
# one search reads it once and a thanks shows up within minutes
PAGE_CACHE_SECONDS = 300
_page_cache = {}
_page_cache_lock = threading.Lock()


def _content_page(shared_state, host, media_path, deadline):
    key = (host, media_path)
    now = time.monotonic()
    with _page_cache_lock:
        cached = _page_cache.get(key)
        if cached and now - cached[0] <= PAGE_CACHE_SECONDS:
            return cached[1]
    response = th_session.fetch_via_requests_session(
        shared_state,
        "GET",
        f"https://{host}{media_path}",
        timeout=DOWNLOAD_REQUEST_TIMEOUT_SECONDS,
        deadline=deadline,
    )
    html = th_metadata.response_html(response)
    with _page_cache_lock:
        for stale in [
            k for k, v in _page_cache.items() if now - v[0] > PAGE_CACHE_SECONDS
        ]:
            del _page_cache[stale]
        _page_cache[key] = (now, html)
    return html


def confirmed_episodes(shared_state, host, media_path, release_name, deadline=None):
    """The release's visible files, or None when its version is not readable.

    ``.episodes`` are the episodes those file names confirm; a version still
    locked, ambiguous or of another quality confirms none (None).
    """
    if not downloads_enabled(shared_state):
        return None
    media_path = th_metadata.parse_media_path(media_path)
    if not media_path:
        return None
    if deadline is None:
        deadline = time.monotonic() + DEADLINE_SECONDS
    html = _content_page(shared_state, host, media_path, deadline)
    result = extract_links(
        html, release_name, host, th_metadata.parse_resolution(release_name)
    )
    return result if result.state == STATE_READY else None


class Source(AbstractDownloadSource):
    initials = hostname

    def get_package_identity(self, url):
        fragment = urlsplit(url).fragment
        if fragment.startswith(_FRAGMENT) and _RELEASE_ID.match(
            fragment[len(_FRAGMENT) :]
        ):
            return f"th:{fragment[len(_FRAGMENT) :]}"
        return None

    def get_download_links(self, shared_state, url, mirrors, title, password):
        if not downloads_enabled(shared_state):
            return {"links": [], "error": "TH downloads are disabled", "terminal": True}
        try:
            result = read_release_links(
                shared_state, url, title, quality=th_metadata.parse_resolution(title)
            )
        except DownloadsDisabledError as e:
            return {"links": [], "error": str(e), "terminal": True}
        if result.state == STATE_READY:
            info(
                f"TH shows {len(result.links)} {result.version or ''} links for {title}"
            )
            return {"links": result.links, "password": result.password}
        if result.state == STATE_GONE or result.mismatch:
            return {"links": [], "error": result.reason, "terminal": True}
        # waiting for the user's own action on TH: Quasarr's protected queue,
        # whose notification links the TH page; the watcher reads it again
        info(f"TH links of {title} need the user's action on TH: {result.reason}")
        return {
            "links": [[url, MANUAL_MIRROR]],
            "protected": True,
            "notification_details": {"reason": THANKS_NOTICE},
        }
