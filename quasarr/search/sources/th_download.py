# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH downloads: the links TH shows the user's own account, nothing more.

TH shows a release's file links only after the user thanked it on the site.
Quasarr never thanks: it reads the content page with the TH session (GET only)
and hands over the links already visible for the requested release. When none
are, the package waits in Quasarr's protected queue until the user has thanked
the release on TH in the browser and asks for a retry.

Downloads are off unless switched on, and then only for the content pages the
user listed as authorized; every other page is refused before any request.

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

A panel whose version or file names contradict the grabbed release's quality
is refused rather than sent.
"""

import re
import time
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from quasarr.constants import DOWNLOAD_REQUEST_TIMEOUT_SECONDS
from quasarr.downloads.mirror_filters import normalize_mirror_token
from quasarr.downloads.sources.helpers.abstract_source import AbstractDownloadSource
from quasarr.providers.log import debug, info
from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_metadata

hostname = "th"
# label of the waiting link in the protected queue; never a hoster name
MANUAL_MIRROR = "th"
PANEL = "article.rel-panel"
VERSION_HEADING = "section.vm header.vm-head h3"
THANKS_GATE = "button[data-thanks], div.ll"
LINK_BOX = "div.rel-links div.hl"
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


def authorized_pages(shared_state):
    """Content pages the user authorized for downloads, as /catalogo/<n> paths."""
    raw = shared_state.values["config"](hostname.upper()).get("authorized_pages")
    pages = (th_metadata.parse_media_path(p) for p in re.split(r"[\s,]+", raw or ""))
    return {p for p in pages if p}


def download_allowed(shared_state, media_path):
    """Downloads are on and this content page is one the user authorized."""
    media_path = th_metadata.parse_media_path(media_path)
    return bool(
        media_path
        and downloads_enabled(shared_state)
        and media_path in authorized_pages(shared_state)
    )


# one content page read: login, renewal and redirects included
DEADLINE_SECONDS = 3 * DOWNLOAD_REQUEST_TIMEOUT_SECONDS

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


def release_url(host, media_path, release_id):
    """The address a TH release is grabbed with: its content page, release in the fragment.

    The fragment is never sent to TH; it only tells Quasarr which release to read.
    """
    media_path = th_metadata.parse_media_path(media_path)
    if not media_path or not _RELEASE_ID.match(str(release_id or "")):
        raise ValueError("Not a TH release")
    return f"https://{host}{media_path}#{_FRAGMENT}{release_id}"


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


def _panel_of(soup, release_name):
    """The one version panel whose version key contains the release name, else None."""
    name = _normalized(re.sub(r"\.(mkv|mp4|avi)$", "", release_name or "", flags=re.I))
    if len(name) < 8:
        return None
    found = [
        panel
        for panel in soup.select(PANEL)
        if name in _normalized(panel.get("data-version-key"))
    ]
    return found[0] if len(found) == 1 else None


def _qualities(text):
    return {f"{int(q)}p" for q in _QUALITY.findall(text or "")}


def extract_links(html, release_name, host, quality=None):
    """The visible file links of one release, named as TH's list names it.

    ``quality`` ("1080p") is the grabbed release's; a panel of another quality,
    or file names of another quality, are refused.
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
    links, internal = [], 0
    for card in panel.select(f"div.rel-links {HOSTER_CARD}"):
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
    page_url, _release_id = target
    if not download_allowed(shared_state, urlsplit(page_url).path):
        raise DownloadsDisabledError("This TH content page is not authorized")
    if deadline is None:
        deadline = time.monotonic() + DEADLINE_SECONDS
    response = th_session.fetch_via_requests_session(
        shared_state,
        "GET",
        page_url,
        timeout=DOWNLOAD_REQUEST_TIMEOUT_SECONDS,
        deadline=deadline,
    )
    if response.status_code in (404, 410):
        return ThLinks(STATE_GONE, reason=f"TH answered {response.status_code}")
    response.raise_for_status()
    result = extract_links(th_metadata.response_html(response), title, host, quality)
    debug(f"TH release links: {result.state}, {len(result.links)} visible")
    return result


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
        # waiting for the user's own action on TH: Quasarr's protected queue
        info(f"TH links of {title} need the user's action on TH: {result.reason}")
        return {"links": [[url, MANUAL_MIRROR]], "protected": True}
