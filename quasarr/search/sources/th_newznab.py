# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH releases for Radarr and Sonarr, limited to authorized content.

Only IMDb searches are answered, and only while TH downloads are on: TH's own
search finds the releases (by the Italian title, each content page's IMDb ID
confirmed), and only releases of content pages the user authorized are
returned, with a link Quasarr's native download flow grabs through
``th_download``. Everything else answers nothing, so TH never offers a release
the user could not download. There is no feed.
"""

import time

from quasarr.constants import (
    SEARCH_CAT_MOVIES,
    SEARCH_CAT_SHOWS,
    SEARCH_FANOUT_DEADLINE_SECONDS,
)
from quasarr.providers.log import debug
from quasarr.providers.sessions import th as th_session
from quasarr.providers.utils import (
    generate_download_link,
    get_base_search_category_id,
    is_imdb_id,
)
from quasarr.search.sources import th_catalog, th_download
from quasarr.search.sources.helpers.search_source import AbstractSearchSource

hostname = "th"
_CATEGORY_NAMES = {SEARCH_CAT_MOVIES: "movies", SEARCH_CAT_SHOWS: "shows"}


class Source(AbstractSearchSource):
    initials = hostname
    language = "it"
    supports_imdb = True
    supports_phrase = False
    supported_categories = [SEARCH_CAT_MOVIES, SEARCH_CAT_SHOWS]
    requires_login = True
    requires_account = True

    def feed(self, shared_state, start_time, search_category):
        return []

    def search(
        self,
        shared_state,
        start_time,
        search_category,
        search_string="",
        season=None,
        episode=None,
        **kwargs,
    ):
        imdb_id = is_imdb_id(search_string)
        authorized = th_download.authorized_pages(shared_state)
        if not imdb_id or not authorized:
            return []
        if not th_download.downloads_enabled(shared_state):
            return []
        category = _CATEGORY_NAMES.get(get_base_search_category_id(search_category))
        if not category:
            return []
        host = th_session.canonical_host(
            shared_state.values["config"]("Hostnames").get(hostname)
        )
        if not host:
            return []
        left = start_time + SEARCH_FANOUT_DEADLINE_SECONDS - time.time()
        try:
            result = th_catalog.search_catalog(
                shared_state,
                category=category,
                imdb_id=imdb_id,
                season=int(season) if season not in (None, "") else None,
                episode=int(episode) if episode not in (None, "") else None,
                deadline=time.monotonic() + max(0.0, left),
            )
        except (th_catalog.CatalogError, ValueError) as e:
            debug(f"TH search skipped: {e}")
            return []

        releases = []
        for record in result.get("records") or []:
            th = record["th"]
            media_path = th.get("media_path")
            # authorized content only, confirmed as this IMDb ID, accepted by
            # Quasarr's release filter for this category and numbering
            if media_path not in authorized or record.get("imdb_id") != imdb_id:
                continue
            if record.get("match") is not True:
                continue
            try:
                url = th_download.release_url(host, media_path, th["release_id"])
            except ValueError:
                continue
            size = record.get("size")
            size_mb = size // (1024 * 1024) if isinstance(size, int) else 0
            releases.append(
                {
                    "details": {
                        "title": record["title"],
                        "hostname": hostname,
                        "imdb_id": imdb_id,
                        "link": generate_download_link(
                            shared_state,
                            record["title"],
                            url,
                            size_mb,
                            "",
                            imdb_id,
                            hostname,
                        ),
                        "size": size or 0,
                        "date": record.get("date") or "",
                        "source": f"https://{host}{media_path}",
                    },
                    "type": "protected",
                }
            )
        debug(f"TH offers {len(releases)} authorized releases for {imdb_id}")
        return releases


def authorized_sources(shared_state):
    """{"th": Source} while TH downloads are on for at least one page, else {}.

    Kept out of the general source registry on purpose: the sites, login and
    category pages never list TH; only searches reach it.
    """
    try:
        if th_download.downloads_enabled(shared_state) and th_download.authorized_pages(
            shared_state
        ):
            return {hostname: Source()}
    except Exception as e:
        debug(f"TH search unavailable: {type(e).__name__}")
    return {}
