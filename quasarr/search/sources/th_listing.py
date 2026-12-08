# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Reads TH release lists through the logged-in TH session.

Kept outside ``templates`` so TH is no source yet: nothing here searches on
its own, and its records carry no download link. The caller names every page
address, so no site address is assumed here.
"""

import time
from dataclasses import dataclass, field
from datetime import timezone

import requests

from quasarr.constants import (
    SEARCH_CAT_MOVIES,
    SEARCH_CAT_SHOWS,
    SEARCH_REQUEST_TIMEOUT_SECONDS,
)
from quasarr.providers.log import debug
from quasarr.providers.sessions import th as th_session
from quasarr.providers.utils import get_base_search_category_id
from quasarr.search.sources import th_metadata

hostname = "th"

# list results, as th_metadata reports them
STATUS_OK = th_metadata.STATUS_OK
STATUS_EMPTY = th_metadata.STATUS_EMPTY
# the markup changed: no list, unknown elements in it, or no readable row
STATUS_MISSING_LIST = th_metadata.STATUS_MISSING_LIST
STATUS_UNRECOGNIZED = th_metadata.STATUS_UNRECOGNIZED
STATUS_PARSE_ERROR = "parse_error"
# a page did not say it is the page that was asked for
STATUS_PAGE_MISMATCH = "page_mismatch"
# the request failed before any markup arrived
STATUS_NETWORK_ERROR = "network_error"
STATUS_HTTP_ERROR = "http_error"
STATUS_SESSION_EXPIRED = "session_expired"
# TH is not configured, its login was skipped or failed
STATUS_UNAVAILABLE = "unavailable"
# a request or redirect would have left the TH origin
STATUS_ORIGIN_ERROR = "origin_error"
# a page body exceeded the session's size limit
STATUS_TOO_LARGE = "too_large"
# the deadline passed before the first page was read
STATUS_DEADLINE = "deadline"

MARKUP_STATUSES = (
    STATUS_MISSING_LIST,
    STATUS_UNRECOGNIZED,
    STATUS_PARSE_ERROR,
    STATUS_PAGE_MISMATCH,
)
REQUEST_STATUSES = (
    STATUS_NETWORK_ERROR,
    STATUS_HTTP_ERROR,
    STATUS_SESSION_EXPIRED,
    STATUS_UNAVAILABLE,
    STATUS_ORIGIN_ERROR,
    STATUS_TOO_LARGE,
)

# hard limit of pages one call may read
MAX_PAGES = 20

_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)

# release details fields that need the download step, which TH does not have
MISSING_DETAILS = ("link", "source")

_KIND_CATEGORIES = {
    th_metadata.KIND_MOVIE: SEARCH_CAT_MOVIES,
    th_metadata.KIND_EPISODE: SEARCH_CAT_SHOWS,
    th_metadata.KIND_SEASON: SEARCH_CAT_SHOWS,
}


@dataclass
class ThListing:
    status: str
    records: list[dict] = field(default_factory=list)
    pages_read: int = 0
    total_pages: int | None = None
    # pages were left unread because the deadline or page limit ran out
    truncated: bool = False
    # rows without release ID or name
    skipped_rows: int = 0
    row_errors: int = 0
    # repeated release IDs, on one page or across pages; the first one is kept
    duplicates: int = 0
    http_status: int | None = None
    error: str | None = None


def format_date(moment):
    """A release date as Quasarr's release details carry it (RFC 822, UTC).

    Day and month names are English whatever the process locale is.
    """
    if moment is None:
        return ""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    m = moment.astimezone(timezone.utc)
    return (
        f"{_DAYS[m.weekday()]}, {m.day:02d} {_MONTHS[m.month - 1]} {m.year:04d} "
        f"{m.hour:02d}:{m.minute:02d}:{m.second:02d} +0000"
    )


def release_category(release, explicit_category=None):
    """Base search category and where it came from.

    A category the caller knows from the page it read wins over the one the
    release name suggests. Unclassified names get none, never movies.
    """
    if explicit_category is not None:
        base = get_base_search_category_id(explicit_category)
        if base is not None:
            return base, "explicit"
    category = _KIND_CATEGORIES.get(release.kind)
    return category, ("name" if category else None)


def to_record(release, explicit_category=None):
    """Release details fields Quasarr uses, plus TH's own metadata.

    ``link`` and ``source`` stay unset: they need TH's release page address
    and download step, which do not exist yet.
    """
    category, category_source = release_category(release, explicit_category)
    season_release = release.kind == th_metadata.KIND_SEASON
    if release.kind == th_metadata.KIND_EPISODE:
        availability = th_metadata.AVAILABILITY_EPISODES
    elif season_release:
        availability = th_metadata.season_availability()
    else:
        availability = None
    return {
        "title": release.name,
        "hostname": hostname,
        "imdb_id": None,
        # a season row's size may be per episode (as TH's detail page states
        # it) or the aggregate's current total: it is never used as the
        # season's size, only kept as listed
        "size": None if season_release else release.size_bytes,
        "date": format_date(release.published),
        "category": category,
        "category_source": category_source,
        "th": {
            "release_id": release.release_id,
            "media_id": release.media_id,
            "display_title": release.title,
            "kind": release.kind,
            "seasons": list(release.seasons),
            "episodes": list(release.episodes),
            "resolution": release.resolution,
            "dynamic_range": list(release.dynamic_range),
            "codec": release.codec,
            "audio": release.audio,
            "release_type": release.release_type,
            "bitrate": release.bitrate,
            "languages": list(release.languages),
            "media_path": release.media_path,
            "availability": availability,
            # verified detail-page values only; unknown until read from it
            "episodes_published": None,
            "episodes_total": None,
            "listed_size": release.size_bytes,
            "size_scope": "unverified" if season_release else "release",
        },
    }


def _fail(listing, status, error):
    listing.status = status
    listing.error = type(error).__name__
    response = getattr(error, "response", None)
    if response is not None:
        listing.http_status = response.status_code
    debug(f"TH list page failed: {status} ({listing.error})")
    return listing


def _valid_max_pages(max_pages):
    if type(max_pages) is not int or not 1 <= max_pages <= MAX_PAGES:  # noqa: E721
        raise ValueError(f"max_pages must be an int from 1 to {MAX_PAGES}")
    return max_pages


def read_listing(
    shared_state,
    page_url,
    explicit_category=None,
    max_pages=1,
    deadline=None,
    timeout=SEARCH_REQUEST_TIMEOUT_SECONDS,
    first_page=1,
):
    """Read up to ``max_pages`` list pages, each release ID once.

    ``page_url`` maps a page number to the page's address, which must be on
    the TH origin; reading starts at ``first_page`` (1 unless a caller pages
    through a list), and every page must name the number it was asked for. ``deadline`` is a ``time.monotonic()`` value
    that covers every request, login and renewal; ``timeout`` caps each
    single request. Pages stop at the last page the pagination names, at an
    empty page, at a page that is not the one asked for, at the first
    failure or at the deadline; releases read before that are kept.

    A page that arrives after the deadline is dropped unparsed; parsing a
    page that arrived in time (at most the session's body limit) is not
    interrupted. Without ``deadline`` only the per-request timeouts apply.
    """
    _valid_max_pages(max_pages)
    if type(first_page) is not int or first_page < 1:  # noqa: E721
        raise ValueError("first_page must be a positive int")
    listing = ThListing(status=STATUS_EMPTY)
    seen = set()

    last = first_page + max_pages - 1
    for number in range(first_page, last + 1):
        try:
            response = th_session.fetch_via_requests_session(
                shared_state,
                "GET",
                page_url(number),
                timeout=timeout,
                deadline=deadline,
            )
        except th_session.DeadlineError:
            listing.truncated = True
            break
        except th_session.OriginError as e:
            return _fail(listing, STATUS_ORIGIN_ERROR, e)
        except th_session.SkippedSiteError as e:
            return _fail(listing, STATUS_UNAVAILABLE, e)
        except th_session.SessionExpiredError as e:
            return _fail(listing, STATUS_SESSION_EXPIRED, e)
        except th_session.ResponseTooLargeError as e:
            return _fail(listing, STATUS_TOO_LARGE, e)
        except requests.HTTPError as e:
            return _fail(listing, STATUS_HTTP_ERROR, e)
        except requests.RequestException as e:
            return _fail(listing, STATUS_NETWORK_ERROR, e)

        if deadline is not None and time.monotonic() >= deadline:
            # the page arrived too late to be used; parsing cannot be cut short
            listing.truncated = True
            break
        page = th_metadata.parse_release_page(th_metadata.response_html(response))
        listing.pages_read += 1
        listing.skipped_rows += page.skipped_rows
        listing.row_errors += page.row_errors
        listing.duplicates += page.duplicates
        if page.total_pages is not None:
            listing.total_pages = page.total_pages

        if page.status == th_metadata.STATUS_MISSING_LIST:
            listing.status = STATUS_MISSING_LIST
            return listing
        if page.status == th_metadata.STATUS_UNRECOGNIZED:
            listing.status = STATUS_UNRECOGNIZED
            return listing
        if page.status == th_metadata.STATUS_ERROR:
            listing.status = STATUS_PARSE_ERROR
            return listing
        # a later page must say which page it is; page 1 may lack pagination
        if page.current_page != number and (number > 1 or page.current_page):
            listing.status = STATUS_PAGE_MISMATCH
            return listing
        if page.status == th_metadata.STATUS_EMPTY:
            break

        for release in page.releases:
            if release.release_id in seen:
                listing.duplicates += 1
                continue
            seen.add(release.release_id)
            listing.records.append(to_record(release, explicit_category))
        listing.status = STATUS_OK

        if not page.has_next_page:
            break
        if number == last:
            listing.truncated = True

    if listing.truncated and not listing.pages_read:
        listing.status = STATUS_DEADLINE
    return listing
