# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Read-only consultation of TH's release catalog: search, feeds, IMDb IDs.

Built on the TH session, the list reader and the release parser. Every
address follows what TH was observed to serve: the release list path
(``/releases`` unless configured otherwise) answers ``q`` with a server-side
search, ``kind`` with a feed of one content kind and ``page`` with a later
page, always with the list markup the parser reads; each row's meta link
points to the content page ``/catalogo/<n>``, which links IMDb. The kind
values are TH's own and are configured at runtime, never assumed.

Nothing here offers a link or a download, and TH stays out of the Newznab
API: these results only describe what TH lists.
"""

import json
import re
import time
from urllib.parse import urlencode, urlsplit

from bs4 import BeautifulSoup

from quasarr.constants import (
    SEARCH_CAT_MOVIES,
    SEARCH_CAT_SHOWS,
    SEARCH_FANOUT_DEADLINE_SECONDS,
    SEARCH_REQUEST_TIMEOUT_SECONDS,
)
from quasarr.providers.imdb_metadata import get_search_titles
from quasarr.providers.log import debug
from quasarr.providers.sessions import th as th_session
from quasarr.providers.utils import is_imdb_id, is_valid_release
from quasarr.search.sources import th_listing, th_metadata

hostname = "th"

DEFAULT_RELEASES_PATH = "/releases"
# query parameters the release list was observed to take
SEARCH_PARAM = "q"
KIND_PARAM = "kind"
PAGE_PARAM = "page"

CATEGORIES = {"movies": SEARCH_CAT_MOVIES, "shows": SEARCH_CAT_SHOWS}

# content pages are large: look up at most this many per search
MAX_IMDB_LOOKUPS = 5
IMDB_CACHE_TABLE = "th_imdb"
IMDB_FOUND_TTL = 30 * 24 * 3600
IMDB_MISSING_TTL = 24 * 3600

STATUS_NOT_CONFIGURED = "not_configured"
# the list exists without rows: TH found nothing
STATUS_NO_RESULTS = "no_results"
# a search page with neither the list nor TH's no-results notice: a changed layout
STATUS_NO_LIST = "no_list"
# an IMDb ID without an Italian title to search for
STATUS_NO_TITLE = "no_title"

_PATH = re.compile(r"^/[A-Za-z0-9_\-/]{0,99}$")
_KIND = re.compile(r"^[A-Za-z0-9_\-]{1,40}$")
_IMDB_ID = re.compile(r"\btt\d{7,9}\b")
_MAX_QUERY = 200


class CatalogError(ValueError):
    """Raised for invalid catalog settings or requests."""


# --- settings and addresses -------------------------------------------------


def valid_path(value):
    value = (value or "").strip()
    return value if _PATH.match(value) and "//" not in value else None


def valid_kind(value):
    value = (value or "").strip()
    return value if _KIND.match(value) else None


def catalog_settings(shared_state):
    """Host, list path and configured kinds; raises CatalogError if unusable."""
    host = th_session.canonical_host(
        shared_state.values["config"]("Hostnames").get(hostname)
    )
    if not host:
        raise CatalogError("TH hostname missing or invalid")
    section = shared_state.values["config"](hostname.upper())
    path = valid_path(section.get("releases_path") or DEFAULT_RELEASES_PATH)
    if not path:
        raise CatalogError("TH releases path invalid")
    kinds = {}
    for name, key in (("movies", "movies_kind"), ("shows", "shows_kind")):
        raw = section.get(key) or ""
        if raw and not valid_kind(raw):
            raise CatalogError(f"TH {key} invalid")
        kinds[name] = raw or None
    return {"host": host, "path": path, "kinds": kinds}


def list_url(host, path, kind=None, query=None, page=1):
    """A release list address in the observed shape: kind, q, then page."""
    params = []
    if kind:
        params.append((KIND_PARAM, kind))
    if query:
        params.append((SEARCH_PARAM, query))
    if page > 1:
        params.append((PAGE_PARAM, str(page)))
    return f"https://{host}{path}" + (f"?{urlencode(params)}" if params else "")


def _deadline(deadline):
    if deadline is not None:
        return deadline
    return time.monotonic() + SEARCH_FANOUT_DEADLINE_SECONDS


def _wall_clock(deadline):
    """The same deadline as an absolute time.time() value."""
    return time.time() + max(0.0, deadline - time.monotonic())


# --- title normalization ----------------------------------------------------


def _numbering_spans(name):
    """Spans of the numbering tokens the parser reads (same patterns, same order)."""
    spans = []
    for pattern in (
        th_metadata._EPISODE,
        th_metadata._CROSS_EPISODE,
        th_metadata._SEASON_RANGE,
        th_metadata._SEASON_WORD,
        th_metadata._SEASON,
    ):
        for match in pattern.finditer(name):
            if all(match.end() <= a or match.start() >= b for a, b in spans):
                spans.append(match.span())
    return sorted(spans)


def _contiguous(numbers):
    return numbers == list(range(numbers[0], numbers[0] + len(numbers)))


def _tag(kind, seasons, episodes, season=None, episode=None):
    """Quasarr's S/E tag for what the parser read, focused on a requested S/E."""
    if kind == th_metadata.KIND_EPISODE and len(seasons) == 1 and episodes:
        s = seasons[0]
        if episode is not None and episode in episodes:
            return f"S{s:02d}E{episode:02d}"
        if len(episodes) > 1 and _contiguous(episodes):
            return f"S{s:02d}E{episodes[0]:02d}-E{episodes[-1]:02d}"
        return f"S{s:02d}E{episodes[0]:02d}"
    if kind == th_metadata.KIND_SEASON and seasons:
        if season is not None and season in seasons:
            return f"S{season:02d}"
        return f"S{seasons[0]:02d}"
    return None


def matching_title(name, kind, seasons, episodes, season=None, episode=None):
    """The release name with its numbering written as Quasarr's S/E tag.

    TH names may number series as ``1x02``, ``Stagione 2``, several episodes or
    a season range, which Quasarr's release filter does not read. Only tokens
    the parser already understood are rewritten; movies, unknown and ambiguous
    names stay as they are. The raw name is always kept beside it.
    """
    tag = _tag(kind, seasons, episodes, season, episode)
    spans = _numbering_spans(name or "")
    if not tag or not spans:
        return name
    out, cursor = [], 0
    for index, (start, end) in enumerate(spans):
        out.append(name[cursor:start])
        if index == 0:
            out.append(tag)
        cursor = end
    out.append(name[cursor:])
    text = "".join(out)
    # separators left twice where later tokens were removed
    return re.sub(r"([ ._-])[ ._-]+", r"\1", text).strip(" ._-")


SCOPE_EPISODE = "episode"
SCOPE_MULTI_EPISODE = "multi_episode"
SCOPE_SEASON = "season"
SCOPE_MULTI_SEASON = "multi_season"


def release_scope(th):
    """Single episode, several episodes, one complete season or several; else the kind."""
    if th["kind"] == th_metadata.KIND_EPISODE:
        return SCOPE_MULTI_EPISODE if len(th["episodes"]) > 1 else SCOPE_EPISODE
    if th["kind"] == th_metadata.KIND_SEASON:
        return SCOPE_MULTI_SEASON if len(th["seasons"]) > 1 else SCOPE_SEASON
    return th["kind"]


def numbering_matches(th, season=None, episode=None):
    """Whether a release covers the requested season and episode.

    A season alone accepts episodes and season releases of that season (ranges
    included). An episode accepts only episode releases that name it, single
    or multi-episode; season releases are not counted as holding it (see
    is_possible_aggregate), and other episodes are excluded.
    """
    if season is None and episode is None:
        return True
    if th["kind"] not in (th_metadata.KIND_EPISODE, th_metadata.KIND_SEASON):
        return False
    if season is not None and season not in th["seasons"]:
        return False
    if episode is not None:
        return th["kind"] == th_metadata.KIND_EPISODE and episode in th["episodes"]
    return True


def is_possible_aggregate(th, season):
    """A season release covering ``season``: it may hold an episode, unconfirmed."""
    return th["kind"] == th_metadata.KIND_SEASON and season in th["seasons"]


def _matches(record, base, query, season, episode):
    th = record["th"]
    if base == SEARCH_CAT_SHOWS:
        if th["kind"] not in (th_metadata.KIND_EPISODE, th_metadata.KIND_SEASON):
            return False
        if not numbering_matches(th, season, episode):
            return False
        title = matching_title(
            record["title"], th["kind"], th["seasons"], th["episodes"], season, episode
        )
        # the season and episode were checked above, ranges included
        return is_valid_release(title, base, query)
    if base == SEARCH_CAT_MOVIES:
        return th["kind"] == th_metadata.KIND_MOVIE and is_valid_release(
            record["title"], base, query
        )
    return False


def accepts(record, base, query, season=None, episode=None):
    """Whether Quasarr's release filter accepts a record for this search."""
    return _matches(record, base, query, season, episode)


# --- IMDb -------------------------------------------------------------------


def parse_imdb_id(html):
    """The IMDb ID a content page links to, or None unless exactly one."""
    ids = set()
    for anchor in BeautifulSoup(html or "", "html.parser").find_all("a", href=True):
        try:
            host = (urlsplit(anchor["href"]).hostname or "").lower()
        except ValueError:
            continue
        if host == "imdb.com" or host.endswith(".imdb.com"):
            ids.update(_IMDB_ID.findall(anchor["href"]))
    return ids.pop() if len(ids) == 1 else None


def _imdb_cache(shared_state):
    return shared_state.values["database"](IMDB_CACHE_TABLE)


def cached_imdb_id(shared_state, media_path):
    """(known, imdb_id) from the cache; known is False when it must be fetched."""
    try:
        entry = json.loads(_imdb_cache(shared_state).retrieve(media_path) or "null")
    except ValueError:
        entry = None
    if not isinstance(entry, dict):
        return False, None
    ttl = IMDB_FOUND_TTL if entry.get("imdb") else IMDB_MISSING_TTL
    if not isinstance(entry.get("at"), (int, float)) or time.time() - entry["at"] > ttl:
        return False, None
    imdb_id = entry.get("imdb")
    return True, imdb_id if isinstance(imdb_id, str) and is_imdb_id(imdb_id) else None


def store_imdb_id(shared_state, media_path, imdb_id):
    _imdb_cache(shared_state).update_store(
        media_path, json.dumps({"imdb": imdb_id, "at": time.time()})
    )


def resolve_imdb_id(shared_state, media_path, deadline=None):
    """The IMDb ID of a TH content page, from the cache or the page itself."""
    media_path = th_metadata.parse_media_path(media_path)
    if not media_path:
        raise CatalogError("Not a TH content page")
    known, imdb_id = cached_imdb_id(shared_state, media_path)
    if known:
        return imdb_id
    settings = catalog_settings(shared_state)
    response = th_session.fetch_via_requests_session(
        shared_state,
        "GET",
        f"https://{settings['host']}{media_path}",
        timeout=SEARCH_REQUEST_TIMEOUT_SECONDS,
        deadline=_deadline(deadline),
    )
    imdb_id = parse_imdb_id(th_metadata.response_html(response))
    store_imdb_id(shared_state, media_path, imdb_id)
    return imdb_id


# --- results ----------------------------------------------------------------


def _result(listing, records, **extra):
    status = listing.status if listing else extra.pop("status")
    if listing and status == th_listing.STATUS_EMPTY:
        status = STATUS_NO_RESULTS
    return {
        "status": status,
        "error": listing.error if listing else None,
        "http_status": listing.http_status if listing else None,
        "pages_read": listing.pages_read if listing else 0,
        "total_pages": listing.total_pages if listing else None,
        "duplicates": listing.duplicates if listing else 0,
        "skipped_rows": listing.skipped_rows if listing else 0,
        "row_errors": listing.row_errors if listing else 0,
        "records": records,
        **extra,
    }


def _annotate(shared_state, record):
    th = record["th"]
    record["raw_title"] = record["title"]
    record["scope"] = release_scope(th)
    # an episode release names its episodes; nothing else confirms one
    record["episode_availability"] = (
        "named" if th["kind"] == th_metadata.KIND_EPISODE else "unconfirmed"
    )
    record["matching_title"] = matching_title(
        record["title"], th["kind"], th["seasons"], th["episodes"]
    )
    media_path = th.get("media_path")
    record["imdb_id"] = (
        cached_imdb_id(shared_state, media_path)[1] if media_path else None
    )
    return record


def _page(value):
    if type(value) is not int or not 1 <= value <= th_metadata.MAX_PAGE_NUMBER:  # noqa: E721
        raise CatalogError("Invalid page")
    return value


def read_feed(shared_state, category, page=1, deadline=None):
    """One page of TH's list for one content kind ("movies" or "shows")."""
    if category not in CATEGORIES:
        raise CatalogError("Unknown category")
    page = _page(page)
    settings = catalog_settings(shared_state)
    kind = settings["kinds"][category]
    if not kind:
        return _result(None, [], status=STATUS_NOT_CONFIGURED, page=page)
    listing = th_listing.read_listing(
        shared_state,
        lambda n: list_url(settings["host"], settings["path"], kind=kind, page=n),
        explicit_category=CATEGORIES[category],
        deadline=_deadline(deadline),
        first_page=page,
    )
    records = [_annotate(shared_state, r) for r in listing.records]
    return _result(listing, records, page=page, category=category)


def search_catalog(
    shared_state,
    query="",
    category=None,
    page=1,
    imdb_id=None,
    season=None,
    episode=None,
    deadline=None,
):
    """TH's own search, one page at a time.

    ``category`` ("movies", "shows" or None) narrows the search with TH's
    configured kind when there is one. An IMDb ID alone is searched by its
    candidate titles in turn (Italian, the Arr title, alternate titles, the
    original title) until one finds releases whose content page confirms the
    ID, within the deadline; at most MAX_IMDB_LOOKUPS content pages are read
    per title. Titles are search terms only: every release kept is confirmed.
    Every result is returned; ``match`` says whether Quasarr's release filter
    would accept it for this category, query, season and episode.
    """
    if category is not None and category not in CATEGORIES:
        raise CatalogError("Unknown category")
    page = _page(page)
    query = " ".join((query or "").split())[:_MAX_QUERY]
    if imdb_id is not None and not is_imdb_id(imdb_id):
        raise CatalogError("Invalid IMDb ID")
    deadline = _deadline(deadline)
    settings = catalog_settings(shared_state)
    base = CATEGORIES.get(category)

    if not query and not imdb_id:
        raise CatalogError("Enter a title or an IMDb ID")
    if query:
        candidates = [query]
    else:
        candidates = [
            " ".join(t.split())[:_MAX_QUERY]
            for t in get_search_titles(
                shared_state, imdb_id, "it", base, deadline=_wall_clock(deadline)
            )
        ]
        if not candidates:
            return _result(None, [], status=STATUS_NO_TITLE, page=page)

    result = None
    tried = []
    for candidate in candidates:
        if tried and time.monotonic() >= deadline:
            break
        tried.append(candidate)
        result = _search_title(
            shared_state,
            settings,
            base,
            category,
            page,
            candidate,
            imdb_id,
            season,
            episode,
            deadline,
        )
        if not imdb_id or result["records"] or result["aggregates"]:
            break
        # TH did not answer this title properly: the next would fare no better
        if result["status"] not in (th_listing.STATUS_OK, STATUS_NO_RESULTS):
            break
    result["titles_tried"] = len(tried)
    return result


def _search_title(
    shared_state,
    settings,
    base,
    category,
    page,
    query,
    imdb_id,
    season,
    episode,
    deadline,
):
    """One TH search for one title, its releases confirmed against ``imdb_id``."""
    kind = settings["kinds"].get(category) if category else None
    listing = th_listing.read_listing(
        shared_state,
        lambda n: list_url(
            settings["host"], settings["path"], kind=kind, query=query, page=n
        ),
        explicit_category=base if kind else None,
        deadline=deadline,
        first_page=page,
    )
    if listing.status == th_listing.STATUS_MISSING_LIST and not listing.records:
        listing.status = STATUS_NO_LIST

    records = [_annotate(shared_state, r) for r in listing.records]
    # season releases that may hold the requested episode, kept apart: they
    # are aggregates whose episodes are not confirmed, so none is attributed
    aggregates = []
    if season is not None and episode is not None:
        aggregates = [r for r in records if is_possible_aggregate(r["th"], season)]
        for record in aggregates:
            record["match"] = None
            record["relevance"] = "possible"
            record["episode_availability"] = "unconfirmed"
    # a requested season or episode narrows the results themselves
    numbered = [r for r in records if numbering_matches(r["th"], season, episode)]
    excluded = len(records) - len(numbered) - len(aggregates)
    records = numbered
    for record in records:
        record["match"] = (
            _matches(record, base, query, season, episode) if base else None
        )

    lookups = unresolved = 0
    if imdb_id:
        checked = set()
        everything = records + aggregates
        for record in everything:
            media_path = record["th"].get("media_path")
            if not media_path or media_path in checked:
                continue
            if record["imdb_id"]:
                checked.add(media_path)
                continue
            known, found = cached_imdb_id(shared_state, media_path)
            if not known:
                if lookups >= MAX_IMDB_LOOKUPS or time.monotonic() >= deadline:
                    continue
                lookups += 1
                try:
                    found = resolve_imdb_id(shared_state, media_path, deadline)
                except Exception as e:
                    debug(f"TH IMDb lookup failed: {type(e).__name__}")
                    continue
            checked.add(media_path)
            # every release of the same content page shares its ID
            for other in everything:
                if other["th"].get("media_path") == media_path:
                    other["imdb_id"] = found
        # releases that could not be compared: no content page, or not looked up
        unresolved = sum(
            1 for r in everything if r["th"].get("media_path") not in checked
        )
        records = [r for r in records if r["imdb_id"] == imdb_id]
        aggregates = [r for r in aggregates if r["imdb_id"] == imdb_id]

    return _result(
        listing,
        records,
        page=page,
        category=category,
        query=query,
        imdb_id=imdb_id,
        imdb_lookups=lookups,
        imdb_unresolved=unresolved,
        season=season,
        episode=episode,
        numbering_excluded=excluded,
        aggregates=aggregates,
    )
