# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Experimental, read-only TH source on Quasarr's native source interface.

It follows AbstractSearchSource (feed and search with the shared start time,
base categories, hostname issues) on top of the TH session and list reader,
but it is kept outside ``templates`` on purpose: nothing discovers or
registers it, so TH stays out of every *arr search. Its releases carry
metadata only. ``link`` and ``source`` are absent, because TH's release page
address and download step do not exist; a release without them could never
be grabbed, and an invented one would lead to a download that does not exist.

The caller names the list page addresses, as for th_listing. Search has no
site search behind it: it filters the newest list pages with Quasarr's native
release filter, so it only finds what those pages show.
"""

import time

from quasarr.constants import (
    FEED_REQUEST_TIMEOUT_SECONDS,
    SEARCH_CAT_MOVIES,
    SEARCH_CAT_SHOWS,
    SEARCH_FANOUT_DEADLINE_SECONDS,
    SEARCH_REQUEST_TIMEOUT_SECONDS,
)
from quasarr.providers.hostname_issues import clear_hostname_issue, mark_hostname_issue
from quasarr.providers.log import debug
from quasarr.providers.utils import (
    get_base_search_category_id,
    is_imdb_id,
    is_valid_release,
)
from quasarr.search.sources import th_listing
from quasarr.search.sources.helpers.search_source import AbstractSearchSource

hostname = "th"

# a release that only describes what TH lists; it cannot be grabbed
RELEASE_TYPE = "metadata"

# list results that mean TH's markup changed: reported as hostname issues
_ISSUE_STATUSES = (*th_listing.MARKUP_STATUSES, th_listing.STATUS_TOO_LARGE)


def _deadline(start_time):
    """The fan-out's shared wall-clock deadline as a monotonic deadline."""
    left = start_time + SEARCH_FANOUT_DEADLINE_SECONDS - time.time()
    return time.monotonic() + max(0.0, left)


def to_release(record):
    """A metadata-only release: release details without link and source."""
    return {
        "details": {
            "title": record["title"],
            "hostname": record["hostname"],
            "imdb_id": record["imdb_id"],
            "size": record["size"],
            "date": record["date"],
        },
        "type": RELEASE_TYPE,
        "category": record["category"],
        "category_source": record["category_source"],
        "th": record["th"],
    }


class Source(AbstractSearchSource):
    initials = hostname
    language = "it"
    supports_imdb = False
    supports_phrase = False
    supported_categories = [SEARCH_CAT_MOVIES, SEARCH_CAT_SHOWS]
    requires_login = True
    requires_account = True

    def __init__(self, page_url, max_pages=1):
        if not callable(page_url):
            raise ValueError("page_url must map a page number to a TH address")
        th_listing._valid_max_pages(max_pages)
        self.page_url = page_url
        self.max_pages = max_pages
        # the last list result, for callers that report on it
        self.last_listing = None

    def _read(self, shared_state, start_time, base_category, operation, timeout):
        if base_category not in self.supported_categories:
            return []
        listing = th_listing.read_listing(
            shared_state,
            self.page_url,
            max_pages=self.max_pages,
            deadline=_deadline(start_time),
            timeout=timeout,
        )
        self.last_listing = listing
        if listing.status in _ISSUE_STATUSES:
            mark_hostname_issue(hostname, operation, f"TH list {listing.status}")
        elif listing.status in (th_listing.STATUS_OK, th_listing.STATUS_EMPTY):
            clear_hostname_issue(hostname)
        else:
            # request and session failures: the session module reports logins
            debug(f"TH {operation} stopped: {listing.status}")
        # unclassified names have no category, so they never count as movies
        return [
            to_release(r) for r in listing.records if r["category"] == base_category
        ]

    def feed(self, shared_state, start_time, search_category):
        base = get_base_search_category_id(search_category)
        return self._read(
            shared_state, start_time, base, "feed", FEED_REQUEST_TIMEOUT_SECONDS
        )

    def search(
        self,
        shared_state,
        start_time,
        search_category,
        search_string="",
        season=None,
        episode=None,
    ):
        if not search_string or is_imdb_id(search_string):
            # TH exposes no IMDb IDs and resolving one needs the *arr metadata
            debug("TH search needs a title phrase")
            return []
        base = get_base_search_category_id(search_category)
        releases = self._read(
            shared_state, start_time, base, "search", SEARCH_REQUEST_TIMEOUT_SECONDS
        )
        return [
            r
            for r in releases
            if is_valid_release(
                r["details"]["title"], base, search_string, season, episode
            )
        ]
