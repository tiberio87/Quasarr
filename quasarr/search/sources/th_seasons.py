# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Season metadata of a TH content page: progress, versions, episode sizes.

Only associations the page markup itself makes (captured live, sanitized):

- the active button of the season bar names its season and holds that
  season's published/total episode count ("Stagione 4" with "8 / 10");
- the heading of the episode list names a season together with "(8 di 10)";
- each version section's header names its season (and quality) next to the
  size per episode ("1,4 GB per episodio").

The page has no release IDs, so nothing here is tied to a list row. Progress
blocks ("in corso", "8 di 10 episodi") are not inside anything that names a
season and are reported without one. Counts never say which episodes exist:
8 of 10 published does not mean episodes 1 to 8. The watch tracker lists
every planned episode and confirms none either. Only the file names a thanked
version shows (``S04E02``, several archive parts, repeated per mirror) confirm
an episode, for that version alone; a locked version confirms nothing.
"""

import json
import re
import time

from bs4 import BeautifulSoup

from quasarr.constants import SEARCH_REQUEST_TIMEOUT_SECONDS
from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_metadata
from quasarr.search.sources.helpers.custom_source import parse_size

hostname = "th"
CACHE_TABLE = "th_seasons"
# aggregates grow as episodes appear: keep a page's reading only briefly
CACHE_TTL = 3600

SEASON_BAR = "div.vx4-seasons button.vx4-season"
SEASON_BAR_COUNT = "small.vx4-season__count"
EPISODE_HEADING = "div.rel-episodes section.rel-episode h3"
VERSION_HEADER = "section.vm header.vm-head"
VERSION_SIZE = "span.vm-size"
PROGRESS = "div.vx4-progress"
PROGRESS_LIVE = "span.vx4-progress__live"
PROGRESS_COUNT = "span.vx4-progress__count"
SERIES_META = ".dt-meta .dt-meta__item"

_SEASON = re.compile(r"\bstagione\s+(\d{1,2})\b", re.I)
_SLASH_COUNT = re.compile(r"^(\d{1,3})\s*/\s*(\d{1,3})$")
_PAREN_COUNT = re.compile(r"\((\d{1,3})\s+di\s+(\d{1,3})\)")
_EPISODES_COUNT = re.compile(r"^(\d{1,3})\s+di\s+(\d{1,3})\s+episodi$", re.I)
_PER_EPISODE = re.compile(r"\bepisodio\s*$", re.I)
_IN_PROGRESS = re.compile(r"\bin corso\b", re.I)


def _text(node):
    return " ".join(node.get_text(" ").split()) if node is not None else ""


def _one_season(text):
    """The season a text names, or None when it names none or several."""
    found = {int(n) for n in _SEASON.findall(text or "")}
    return found.pop() if len(found) == 1 else None


def _counts(match):
    published, total = int(match.group(1)), int(match.group(2))
    return (published, total) if 0 <= published <= total and total >= 1 else None


def _episode_size(text):
    """Bytes of a per-episode size; None unless the text says it is per episode."""
    if not _PER_EPISODE.search(text or ""):
        return None
    size_mb = parse_size(text)
    return size_mb * 1024 * 1024 if size_mb else None


def parse_season_details(html):
    """Season metadata a content page states; see the module docstring."""
    soup = BeautifulSoup(html or "", "html.parser")
    seasons = {}
    conflicts = set()

    def season_entry(number):
        return seasons.setdefault(
            number,
            {"season": number, "published": None, "total": None, "sources": []},
        )

    def add_counts(number, counts, source):
        entry = season_entry(number)
        if counts is None:
            return
        if (
            entry["total"] is not None
            and (entry["published"], entry["total"]) != counts
        ):
            conflicts.add(number)
            return
        entry["published"], entry["total"] = counts
        entry["sources"].append(source)

    for button in soup.select(SEASON_BAR):
        count_node = button.select_one(SEASON_BAR_COUNT)
        count_text = _text(count_node)
        label = _text(button)
        if count_text:
            label = label.replace(count_text, " ")
        number = _one_season(label)
        if number is None:
            continue
        season_entry(number)
        if count_node is not None and (m := _SLASH_COUNT.match(count_text)):
            add_counts(number, _counts(m), "season_bar")

    for heading in soup.select(EPISODE_HEADING):
        text = _text(heading)
        number = _one_season(text)
        if number is not None and (m := _PAREN_COUNT.search(text)):
            add_counts(number, _counts(m), "episode_list")

    for number, entry in seasons.items():
        if number in conflicts:
            entry["published"] = entry["total"] = None
            entry["availability"] = th_metadata.AVAILABILITY_UNVERIFIED
            entry["conflict"] = True
        else:
            # the count alone decides; it never says which episodes exist
            entry["availability"] = th_metadata.season_availability(
                entry["published"], entry["total"]
            )
            entry["conflict"] = False
        # a count is not a list: no single episode is ever confirmed by it
        entry["episode_availability"] = "unconfirmed"

    versions = []
    for header in soup.select(VERSION_HEADER):
        heading = header.find("h3")
        title = _text(heading)
        if not title:
            continue
        versions.append(
            {
                "title": title[:200],
                "season": _one_season(title),
                "resolution": th_metadata.parse_resolution(title),
                # per episode, as the page states it: never a season total
                "episode_size": _episode_size(_text(header.select_one(VERSION_SIZE))),
            }
        )

    progress = []
    for block in soup.select(PROGRESS):
        m = _EPISODES_COUNT.match(_text(block.select_one(PROGRESS_COUNT)))
        live = _IN_PROGRESS.search(_text(block.select_one(PROGRESS_LIVE)))
        if m or live:
            counts = _counts(m) if m else None
            entry = {
                "in_progress_label": bool(live),
                "published": counts[0] if counts else None,
                "total": counts[1] if counts else None,
                # nothing around these blocks names a season
                "season": None,
            }
            # the page repeats the same block (once per host box): count it once
            same = next((p for p in progress if _same_progress(p, entry)), None)
            if same:
                same["repeats"] += 1
            else:
                progress.append({**entry, "repeats": 1})
    stated = {(e["published"], e["total"]) for e in seasons.values() if e["total"]}
    for entry in progress:
        # equal to a count a season states: shown there already, not assigned
        entry["matches_stated_count"] = (entry["published"], entry["total"]) in stated

    notes = []
    for number in sorted(conflicts):
        notes.append(f"Season {number}: the page states different episode counts")
    for item in versions:
        if item["season"] is not None and item["season"] not in seasons:
            notes.append(
                f"A version names season {item['season']}, which the season bar lacks"
            )
        if item["episode_size"] is None:
            notes.append(f"{item['title']}: no size stated per episode")

    version_panels = _version_panels(soup)

    series_in_progress = any(
        _IN_PROGRESS.search(_text(node)) for node in soup.select(SERIES_META)
    )
    return {
        "seasons": [seasons[n] for n in sorted(seasons)],
        "versions": versions,
        "progress": progress,
        "version_panels": version_panels,
        "series_in_progress": series_in_progress,
        "notes": notes,
    }


def _version_panels(soup):
    """Per series version: its own statement and the episodes its files confirm."""
    from quasarr.search.sources import th_download

    panels = []
    for panel in soup.select(th_download.SEASON_PANEL):
        text = th_download._season_panel_text(soup, panel)
        locked = panel.select_one(th_download.THANKS_GATE) is not None
        confirmed = set()
        if not locked:
            for anchor in panel.select(
                f"{th_download.SERIES_LINK_BOX} {th_download.HOSTER_CARD} "
                f"{th_download.FILE_LINK}"
            ):
                if any(c in th_download.PROMOTION for c in anchor.get("class", [])):
                    continue
                confirmed |= th_download.file_episodes(anchor.get("href") or "")
        panels.append(
            {
                "title": text[:200],
                "resolution": th_metadata.parse_resolution(text),
                "locked": locked,
                # only file names confirm episodes, and only for this version
                "confirmed_episodes": [
                    f"S{s:02d}E{e:02d}" for s, e in sorted(confirmed)
                ],
            }
        )
    return panels


def _same_progress(a, b):
    keys = ("in_progress_label", "published", "total")
    return all(a[k] == b[k] for k in keys)


def _cache(shared_state):
    return shared_state.values["database"](CACHE_TABLE)


def season_details(shared_state, media_path, deadline=None):
    """Season metadata of a content page, read at most once per CACHE_TTL."""
    from quasarr.search.sources import th_catalog

    # a path on the configured host only, as list rows give it
    if not isinstance(media_path, str) or not media_path.startswith("/"):
        media_path = None
    media_path = th_metadata.parse_media_path(media_path)
    if not media_path:
        raise th_catalog.CatalogError("Not a TH content page")
    try:
        cached = json.loads(_cache(shared_state).retrieve(media_path) or "null")
    except ValueError:
        cached = None
    if (
        isinstance(cached, dict)
        and isinstance(cached.get("at"), (int, float))
        and time.time() - cached["at"] <= CACHE_TTL
        and isinstance(cached.get("details"), dict)
    ):
        return {**cached["details"], "read_at": cached["at"]}

    settings = th_catalog.catalog_settings(shared_state)
    response = th_session.fetch_via_requests_session(
        shared_state,
        "GET",
        f"https://{settings['host']}{media_path}",
        timeout=SEARCH_REQUEST_TIMEOUT_SECONDS,
        deadline=deadline or time.monotonic() + SEARCH_REQUEST_TIMEOUT_SECONDS,
    )
    html = th_metadata.response_html(response)
    details = parse_season_details(html)
    now = time.time()
    _cache(shared_state).update_store(
        media_path, json.dumps({"details": details, "at": now})
    )
    # the same page answers the IMDb lookup: keep it instead of reading twice
    th_catalog.store_imdb_id(shared_state, media_path, th_catalog.parse_imdb_id(html))
    return {**details, "read_at": now}
