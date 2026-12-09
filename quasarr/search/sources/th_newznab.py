# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH releases for Radarr and Sonarr, while TH downloads are switched on.

Only IMDb searches are answered: TH's own search finds the releases (by the
Italian title, each content page's IMDb ID confirmed), and only releases
Quasarr's release filter accepts are returned, with a link the native download
flow grabs through ``th_download``. TH itself shows a release's files only
after the user thanked it on the site, by hand. There is no feed.

Sonarr rejects a season release in an episode search ("full season pack")
and reads ``S04E01E03`` as episodes 1 to 3, so an episode search offers each
season release of the requested season as that one episode, and only when
the version's own visible file names confirm it: one release per confirmed
episode, downloading only that episode's files. A published count, or a
version not yet thanked, confirms nothing.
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
from quasarr.search.sources import th_catalog, th_download, th_metadata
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
        if not imdb_id:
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
        deadline = time.monotonic() + max(0.0, left)
        try:
            season = int(season) if season not in (None, "") else None
            episode = int(episode) if episode not in (None, "") else None
            result = th_catalog.search_catalog(
                shared_state,
                category=category,
                imdb_id=imdb_id,
                season=season,
                episode=episode,
                deadline=deadline,
            )
        except (th_catalog.CatalogError, ValueError) as e:
            debug(f"TH search skipped: {e}")
            return []

        releases = []
        for record in result.get("records") or []:
            th = record["th"]
            # confirmed as this IMDb ID, accepted by Quasarr's release filter
            # for this category and numbering
            if not th.get("media_path") or record.get("imdb_id") != imdb_id:
                continue
            if record.get("match") is not True:
                continue
            release = _release(shared_state, host, record, imdb_id)
            if release:
                releases.append(release)
        if season is not None and episode is not None:
            releases.extend(
                _confirmed_episode_releases(
                    shared_state, host, result, imdb_id, season, episode, deadline
                )
            )
        debug(f"TH offers {len(releases)} releases for {imdb_id}")
        return releases


def _release(shared_state, host, record, imdb_id, title=None, episode=None, size=None):
    th = record["th"]
    media_path = th["media_path"]
    try:
        url = th_download.release_url(host, media_path, th["release_id"], episode)
    except (KeyError, ValueError):
        return None
    title = title or record["title"]
    size = record.get("size") if size is None else size
    size_mb = size // (1024 * 1024) if isinstance(size, int) else 0
    return {
        "details": {
            "title": title,
            "hostname": hostname,
            "imdb_id": imdb_id,
            "link": generate_download_link(
                shared_state, title, url, size_mb, "", imdb_id, hostname
            ),
            "size": size or 0,
            "date": record.get("date") or "",
            "source": f"https://{host}{media_path}",
        },
        "type": "protected",
    }


def _confirmed_episode_releases(
    shared_state, host, result, imdb_id, season, episode, deadline
):
    """The requested episode out of season releases whose files confirm it."""
    releases = []
    wanted = (season, episode)
    for record in result.get("aggregates") or []:
        th = record["th"]
        if not th.get("media_path") or record.get("imdb_id") != imdb_id:
            continue
        try:
            found = th_download.confirmed_episodes(
                shared_state, host, th["media_path"], record["title"], deadline
            )
        except Exception as e:
            debug(f"TH episodes of a season release not read: {type(e).__name__}")
            continue
        if found is None or wanted not in found.episodes:
            continue
        title = th_catalog.matching_title(
            record["title"], th_metadata.KIND_EPISODE, [season], [episode]
        )
        as_episode = {
            **record,
            "th": {
                **th,
                "kind": th_metadata.KIND_EPISODE,
                "seasons": [season],
                "episodes": [episode],
            },
        }
        # the same release filter as any episode release
        if not th_catalog.accepts(
            as_episode, SEARCH_CAT_SHOWS, result.get("query") or "", season, episode
        ):
            continue
        release = _release(
            shared_state,
            host,
            record,
            imdb_id,
            title,
            wanted,
            size=found.episode_size or 0,
        )
        if release:
            releases.append(release)
    return releases


def authorized_sources(shared_state):
    """{"th": Source} while TH downloads are on, else {}.

    Kept out of the general source registry on purpose: the sites, login and
    category pages never list TH; only searches reach it.
    """
    try:
        if th_download.downloads_enabled(shared_state):
            return {hostname: Source()}
    except Exception as e:
        debug(f"TH search unavailable: {type(e).__name__}")
    return {}
