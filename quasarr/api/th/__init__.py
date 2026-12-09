# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""TH page: settings, login check, feeds, catalog search and grabs.

TH is not a Newznab source. A grab from this page goes through Quasarr's own
download flow (see downloads.py); the page never renders site data as HTML.
"""

import time
from urllib.parse import urlsplit, urlunsplit

import requests
from bottle import request, response

from quasarr.api.th.downloads import setup_th_download_routes
from quasarr.constants import SEARCH_FANOUT_DEADLINE_SECONDS
from quasarr.providers.auth import require_api_key
from quasarr.providers.html_templates import json_for_script, render_form
from quasarr.providers.sessions import th as th_session
from quasarr.search.sources import th_catalog, th_download, th_metadata, th_seasons
from quasarr.storage.config import Config

_SETTING_KEYS = ("releases_path", "movies_kind", "shows_kind")


def _json(status=200, **body):
    response.content_type = "application/json"
    response.status = status
    return body


def _int(value, default=None):
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise th_catalog.CatalogError("Not a number") from None
    if number < 0 or number > 100000:
        raise th_catalog.CatalogError("Number out of range")
    return number


def read_settings(shared_state):
    section = Config("TH")
    return {
        "hostname": Config("Hostnames").get("th") or "",
        "user_set": bool(section.get("user")),
        "password_set": bool(section.get("password")),
        "releases_path": section.get("releases_path")
        or th_catalog.DEFAULT_RELEASES_PATH,
        "movies_kind": section.get("movies_kind") or "",
        "shows_kind": section.get("shows_kind") or "",
        "downloads_enabled": section.get("downloads_enabled") is True,
        "authorized_pages": sorted(th_download.authorized_pages(shared_state)),
        "skip_login": bool(
            shared_state.values["database"]("skip_login").retrieve("th")
        ),
    }


def save_settings(shared_state, data):
    """Validate everything first, then save; returns an error message or None."""
    if not isinstance(data, dict):
        return "Invalid JSON payload"
    updates = {}
    if "hostname" in data:
        raw = str(data["hostname"] or "").strip()
        host = th_session.canonical_host(raw) if raw else ""
        if raw and not host:
            return "Enter a plain hostname, without https:// or a path."
        updates[("Hostnames", "th")] = host
    for key in ("user", "password"):
        # empty fields keep the stored value; they are never sent back
        value = data.get(key)
        if isinstance(value, str) and value:
            updates[("TH", key)] = value
    if "releases_path" in data:
        path = th_catalog.valid_path(data["releases_path"] or "")
        if not path:
            return "The list path must start with / and use letters, digits, - or _."
        updates[("TH", "releases_path")] = path
    for key in ("movies_kind", "shows_kind"):
        if key in data:
            raw = str(data[key] or "").strip()
            if raw and not th_catalog.valid_kind(raw):
                return "Kind values use letters, digits, - or _ only."
            updates[("TH", key)] = raw

    if "downloads_enabled" in data:
        if not isinstance(data["downloads_enabled"], bool):
            return "downloads_enabled must be true or false."
        updates[("TH", "downloads_enabled")] = str(data["downloads_enabled"])
    if "authorized_pages" in data:
        raw = data["authorized_pages"]
        entries = raw if isinstance(raw, list) else str(raw or "").split()
        host = updates.get(("Hostnames", "th"), Config("Hostnames").get("th") or "")
        pages = []
        for entry in entries:
            page = authorized_page(entry, host)
            if not page:
                return (
                    "Authorized pages are TH content pages: a path such as "
                    "/catalogo/123 or the page's address on the TH hostname."
                )
            if page not in pages:
                pages.append(page)
        updates[("TH", "authorized_pages")] = " ".join(pages)

    login_changed = any(
        key in (("Hostnames", "th"), ("TH", "user"), ("TH", "password"))
        and Config(key[0]).get(key[1]) != value
        for key, value in updates.items()
    )
    for (section, key), value in updates.items():
        Config(section).save(key, value)
    if login_changed:
        # a session of the previous host or account must not be reused
        th_session.invalidate_session(shared_state)
    return None


def authorized_page(entry, host):
    """The content path of an entry: a path, or a page address on the TH host."""
    entry = str(entry or "").strip()
    try:
        parts = urlsplit(entry)
    except ValueError:
        return None
    if parts.netloc:
        if not host or th_session.canonical_host(parts.netloc) != host:
            return None
        entry = urlunsplit(("", "", parts.path, parts.query, parts.fragment))
    return th_metadata.parse_media_path(entry)


def set_page_authorized(shared_state, media_path, authorized):
    """Add or remove one content page; returns the error message or None."""
    page = th_metadata.parse_media_path(media_path)
    if not page or not isinstance(authorized, bool):
        return "A TH content path and authorized true or false are required."
    pages = sorted(th_download.authorized_pages(shared_state) - {page})
    if authorized:
        pages.append(page)
    Config("TH").save("authorized_pages", " ".join(pages))
    return None


_REQUEST_ERRORS = (
    requests.RequestException,
    th_session.SkippedSiteError,
    th_session.SessionExpiredError,
    th_session.OriginError,
)


def _deadline():
    return time.monotonic() + SEARCH_FANOUT_DEADLINE_SECONDS


def setup_th_routes(app, shared_state):
    setup_th_download_routes(app, shared_state)

    @app.get("/th")
    def th_page():
        return th_page_html(shared_state)

    @app.get("/api/th/settings")
    @require_api_key
    def get_th_settings():
        return _json(success=True, settings=read_settings(shared_state))

    @app.put("/api/th/settings")
    @require_api_key
    def put_th_settings():
        error = save_settings(shared_state, request.json)
        if error:
            return _json(400, success=False, error=error)
        return _json(success=True, settings=read_settings(shared_state))

    @app.post("/api/th/authorized")
    @require_api_key
    def th_authorize_page():
        data = request.json or {}
        error = set_page_authorized(
            shared_state, data.get("media_path"), data.get("authorized")
        )
        if error:
            return _json(400, success=False, error=error)
        return _json(success=True, settings=read_settings(shared_state))

    @app.post("/api/th/session")
    @require_api_key
    def check_th_session():
        """Log in now with the stored settings, replacing the stored session."""
        try:
            sess = th_session.create_and_persist_session(shared_state, _deadline())
        except th_session.DeadlineError:
            return _json(504, success=False, error="TH did not answer in time.")
        except _REQUEST_ERRORS as e:
            return _json(
                502, success=False, error=f"TH login failed ({type(e).__name__})"
            )
        if sess is None:
            return _json(
                502,
                success=False,
                error="Login failed. Check hostname and credentials; "
                "the Sites page shows the reason.",
            )
        return _json(success=True)

    @app.get("/api/th/feed")
    @require_api_key
    def th_feed():
        try:
            result = th_catalog.read_feed(
                shared_state,
                request.query.get("category"),
                page=_int(request.query.get("page"), 1),
                deadline=_deadline(),
            )
        except th_catalog.CatalogError as e:
            return _json(400, success=False, error=str(e))
        return _json(success=True, result=result)

    @app.get("/api/th/search")
    @require_api_key
    def th_search():
        query = request.query
        try:
            result = th_catalog.search_catalog(
                shared_state,
                query=query.getunicode("q") or "",
                category=query.get("category") or None,
                page=_int(query.get("page"), 1),
                imdb_id=(query.get("imdb") or "").strip() or None,
                season=_int(query.get("season")),
                episode=_int(query.get("episode")),
                deadline=_deadline(),
            )
        except th_catalog.CatalogError as e:
            return _json(400, success=False, error=str(e))
        return _json(success=True, result=result)

    @app.post("/api/th/seasons")
    @require_api_key
    def th_seasons_details():
        media_path = (request.json or {}).get("media_path")
        try:
            details = th_seasons.season_details(shared_state, media_path, _deadline())
        except th_catalog.CatalogError as e:
            return _json(400, success=False, error=str(e))
        except (*_REQUEST_ERRORS, th_session.DeadlineError) as e:
            return _json(
                502, success=False, error=f"TH request failed ({type(e).__name__})"
            )
        return _json(success=True, details=details)

    @app.post("/api/th/imdb")
    @require_api_key
    def th_imdb():
        media_path = (request.json or {}).get("media_path")
        try:
            imdb_id = th_catalog.resolve_imdb_id(shared_state, media_path, _deadline())
        except th_catalog.CatalogError as e:
            return _json(400, success=False, error=str(e))
        except (*_REQUEST_ERRORS, th_session.DeadlineError) as e:
            return _json(
                502, success=False, error=f"TH request failed ({type(e).__name__})"
            )
        return _json(success=True, imdb_id=imdb_id)


def th_page_html(shared_state):
    body = (
        '<script type="application/json" id="th-config">'
        + json_for_script({"categories": list(th_catalog.CATEGORIES)})
        + "</script>"
        + _PAGE_HTML
    )
    return render_form("TH metadata", body, _PAGE_SCRIPT + _PAGE_STYLE)


_PAGE_HTML = """
<div class="th" id="th">
  <p class="th-note">TH releases reach Radarr, Sonarr and the "Send" button only for the authorized pages below, with downloads switched on. Use "Authorize" on a result for content you have the right to download; it covers that content page. Quasarr hands over only the links TH already shows your account; otherwise the release waits in the CAPTCHA queue until you have thanked it on TH yourself.</p>

  <details class="th-box" id="th-settings-box">
    <summary>Settings</summary>
    <div class="th-grid">
      <label for="th-hostname">Hostname</label>
      <input id="th-hostname" type="text" autocomplete="off" placeholder="host only">
      <label for="th-user">Username</label>
      <input id="th-user" type="text" autocomplete="off" placeholder="unchanged">
      <label for="th-password">Password</label>
      <input id="th-password" type="password" autocomplete="new-password" placeholder="unchanged">
      <label for="th-path">List path</label>
      <input id="th-path" type="text" autocomplete="off">
      <label for="th-movies-kind">Movies kind</label>
      <input id="th-movies-kind" type="text" autocomplete="off" placeholder="value of kind= in TH's movie list address">
      <label for="th-shows-kind">Shows kind</label>
      <input id="th-shows-kind" type="text" autocomplete="off" placeholder="value of kind= in TH's show list address">
      <label for="th-downloads-enabled">Downloads</label>
      <label class="th-check"><input id="th-downloads-enabled" type="checkbox"> only for the authorized pages below</label>
      <label for="th-authorized">Authorized pages</label>
      <textarea id="th-authorized" rows="2" placeholder="filled by the Authorize buttons; a TH page address or /catalogo/123 per line also works"></textarea>
    </div>
    <p class="th-actions">
      <button type="button" class="btn-primary" id="th-save">Save</button>
      <button type="button" class="btn-secondary" id="th-login">Check login</button>
    </p>
    <p class="th-status" id="th-settings-status"></p>
  </details>

  <div class="th-box">
    <div class="th-grid">
      <label for="th-q">Title</label>
      <input id="th-q" type="search" autocomplete="off">
      <label for="th-imdb">IMDb ID</label>
      <input id="th-imdb" type="text" autocomplete="off" placeholder="tt0000000 (optional)">
      <label for="th-category">Category</label>
      <select id="th-category">
        <option value="">All</option>
        <option value="movies">Movies</option>
        <option value="shows">Shows</option>
      </select>
      <label for="th-season">Season / episode</label>
      <span class="th-se">
        <input id="th-season" type="number" min="0" placeholder="S">
        <input id="th-episode" type="number" min="0" placeholder="E">
      </span>
    </div>
    <p class="th-actions">
      <button type="button" class="btn-primary" id="th-search">Search</button>
      <button type="button" class="btn-secondary" id="th-feed-movies">Movies feed</button>
      <button type="button" class="btn-secondary" id="th-feed-shows">Shows feed</button>
    </p>
  </div>

  <p class="th-status" id="th-downloads"></p>
  <p class="th-status" id="th-status"></p>
  <div class="th-table-wrap">
    <table class="th-table" id="th-results" hidden>
      <thead><tr>
        <th>Release</th><th>Kind</th><th>Video</th><th>Languages</th>
        <th>Size</th><th>Date</th><th>IMDb</th><th>Filter</th><th>JDownloader</th>
      </tr></thead>
      <tbody></tbody>
    </table>
    <div class="th-box" id="th-seasons" hidden></div>
    <p class="th-note" id="th-aggregates-note" hidden>Season releases that may contain this episode. TH updates them as episodes appear; which episodes they hold is not confirmed.</p>
    <table class="th-table" id="th-aggregates" hidden>
      <thead><tr>
        <th>Release</th><th>Kind</th><th>Video</th><th>Languages</th>
        <th>Size</th><th>Date</th><th>IMDb</th><th>Filter</th><th>JDownloader</th>
      </tr></thead>
      <tbody></tbody>
    </table>
  </div>
  <p class="th-actions">
    <button type="button" class="btn-secondary" id="th-prev" hidden>Previous</button>
    <span id="th-page"></span>
    <button type="button" class="btn-secondary" id="th-next" hidden>Next</button>
  </p>
  <p><button type="button" class="btn-secondary" onclick="location.href='/'">Back</button></p>
</div>
"""

_PAGE_SCRIPT = r"""
<script>
(function() {
  var $ = function(id) { return document.getElementById(id); };
  var last = null;
  var downloadsEnabled = false;
  var authorizedPages = [];
  var STATUS_TEXT = {
    ok: 'Results', no_results: 'TH found nothing.',
    no_list: 'TH answered without a result list or a no-results notice: its layout may have changed.',
    not_configured: 'Set the kind value for this category in Settings first.',
    no_title: 'No Italian title is known for this IMDb ID.',
    unavailable: 'TH is not usable: check hostname, credentials and login.',
    session_expired: 'TH keeps showing its login page.',
    network_error: 'TH could not be reached.', http_error: 'TH answered with an error.',
    deadline: 'TH did not answer in time.', origin_error: 'TH redirected outside its site.',
    too_large: 'TH sent a page that is too large.',
    missing_list: 'TH answered without its release list: its layout may have changed.',
    unrecognized: 'TH changed its release list.', parse_error: 'TH rows could not be read.',
    page_mismatch: 'TH did not return the requested page.'
  };

  function api(path, body, method) {
    return quasarrApiFetch(path, {
      method: method || (body === undefined ? 'GET' : 'POST'),
      headers: {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)
    }).then(function(r) {
      return r.json().catch(function() { return {success: false, error: 'HTTP ' + r.status}; });
    }).catch(function() { return {success: false, error: 'Quasarr did not answer'}; });
  }
  function say(id, text, bad) { var el = $(id); el.textContent = text || ''; el.classList.toggle('th-bad', !!bad); }
  function cell(row, text) { var td = document.createElement('td'); td.textContent = text == null ? '' : String(text); row.appendChild(td); return td; }
  function size(bytes) {
    // null: the site left the size empty; 0: it named a unit without a number
    if (!bytes) return 'unknown';
    var gib = bytes / 1073741824;
    return gib >= 1 ? gib.toFixed(1) + ' GiB' : Math.round(bytes / 1048576) + ' MiB';
  }
  function numbering(r) {
    var th = r.th, s = 'S' + th.seasons.join('-');
    if (r.scope === 'episode') return s + ' E' + th.episodes[0] + ' (episode)';
    if (r.scope === 'multi_episode') return s + ' E' + th.episodes.join(',') + ' (multi-episode)';
    var state = {in_progress: 'season in progress', complete: 'complete season'}[th.availability] ||
      'season, availability not verified';
    if (r.scope === 'season' || r.scope === 'multi_season') {
      var counts = th.episodes_total ? ' ' + th.episodes_published + '/' + th.episodes_total + ' episodes' : '';
      return s + ' (' + state + counts + ')';
    }
    return th.kind;
  }

  function loadSettings() {
    api('/api/th/settings').then(function(data) {
      if (!data.success) { say('th-settings-status', data.error, true); return; }
      var s = data.settings;
      downloadsEnabled = !!s.downloads_enabled;
      authorizedPages = s.authorized_pages || [];
      $('th-downloads').textContent = downloadsEnabled ? '' : 'TH downloads are disabled: results are metadata only.';
      $('th-hostname').value = s.hostname;
      $('th-path').value = s.releases_path;
      $('th-movies-kind').value = s.movies_kind;
      $('th-shows-kind').value = s.shows_kind;
      $('th-downloads-enabled').checked = !!s.downloads_enabled;
      $('th-authorized').value = (s.authorized_pages || []).join('\n');
      $('th-user').placeholder = s.user_set ? 'unchanged' : 'not set';
      $('th-password').placeholder = s.password_set ? 'unchanged' : 'not set';
      if (!s.hostname || !s.user_set || !s.password_set || (!s.movies_kind && !s.shows_kind)) {
        $('th-settings-box').open = true;
      }
      if (s.skip_login) say('th-settings-status', 'Login is skipped for TH on the Sites page.', true);
    });
  }

  $('th-save').addEventListener('click', function() {
    var body = {
      hostname: $('th-hostname').value, releases_path: $('th-path').value,
      movies_kind: $('th-movies-kind').value, shows_kind: $('th-shows-kind').value,
      user: $('th-user').value, password: $('th-password').value,
      downloads_enabled: $('th-downloads-enabled').checked,
      authorized_pages: $('th-authorized').value.split(/[\s,]+/).filter(Boolean)
    };
    api('/api/th/settings', body, 'PUT').then(function(data) {
      $('th-password').value = '';
      $('th-user').value = '';
      if (data.success) { say('th-settings-status', 'Saved.'); loadSettings(); }
      else say('th-settings-status', data.error, true);
    });
  });
  $('th-login').addEventListener('click', function() {
    say('th-settings-status', 'Logging in…');
    api('/api/th/session', {}).then(function(data) {
      say('th-settings-status', data.success ? 'Login OK.' : data.error, !data.success);
    });
  });

  var lastResult = null;
  function setAuthorized(mediaPath, authorized) {
    api('/api/th/authorized', {media_path: mediaPath, authorized: authorized}).then(function(data) {
      if (!data.success) { say('th-status', data.error || 'error', true); return; }
      authorizedPages = data.settings.authorized_pages || [];
      $('th-authorized').value = authorizedPages.join('\n');
      if (lastResult) render(lastResult);
    });
  }

  function render(result) {
    lastResult = result;
    var table = $('th-results'), body = table.querySelector('tbody');
    var aggTable = $('th-aggregates'), aggBody = aggTable.querySelector('tbody');
    var aggregates = result.aggregates || [];
    body.textContent = '';
    aggBody.textContent = '';
    say('th-status', (STATUS_TEXT[result.status] || result.status) +
      (result.status === 'ok' ? ': ' + result.records.length : '') +
      (result.query ? ' — searched for “' + result.query + '”' : '') +
      (result.numbering_excluded ? ' — ' + result.numbering_excluded + ' other seasons or episodes left out' : '') +
      (aggregates.length ? ' — ' + aggregates.length + ' season releases listed apart' : '') +
      (result.imdb_unresolved ? ' — ' + result.imdb_unresolved + ' releases not checked against IMDb' : ''),
      ['ok', 'no_results'].indexOf(result.status) < 0);
    result.records.forEach(function(r) { addRow(body, r); });
    aggregates.forEach(function(r) { addRow(aggBody, r); });
    table.hidden = !result.records.length;
    aggTable.hidden = !aggregates.length;
    $('th-aggregates-note').hidden = !aggregates.length;
    var page = result.page || 1, total = result.total_pages;
    $('th-page').textContent = result.pages_read ? 'Page ' + page + (total ? ' of ' + total : '') : '';
    $('th-prev').hidden = page <= 1;
    $('th-next').hidden = !(total && page < total);
  }

  function addRow(body, r) {
      var row = document.createElement('tr'), th = r.th;
      var name = cell(row, r.raw_title);
      if (r.matching_title !== r.raw_title) {
        var small = document.createElement('div');
        small.className = 'th-sub';
        small.textContent = 'as ' + r.matching_title;
        name.appendChild(small);
      }
      cell(row, numbering(r));
      cell(row, [th.resolution, th.codec, (th.dynamic_range || []).join('+')].filter(Boolean).join(' '));
      cell(row, (th.languages || []).join(', '));
      cell(row, th.size_scope === 'unverified'
        ? (th.listed_size ? 'listed ' + size(th.listed_size) + ' (per episode or total: not verified)' : 'unknown')
        : size(r.size));
      cell(row, r.date ? new Date(r.date).toLocaleDateString() : '');
      var imdb = cell(row, r.imdb_id || '');
      if (!r.imdb_id && th.media_path) {
        var button = document.createElement('button');
        button.type = 'button'; button.className = 'btn-secondary th-small'; button.textContent = 'Find';
        button.addEventListener('click', function() {
          button.disabled = true;
          api('/api/th/imdb', {media_path: th.media_path}).then(function(data) {
            imdb.textContent = data.success ? (data.imdb_id || 'none') : 'error';
          });
        });
        imdb.appendChild(button);
      }
      if (th.media_path && (r.category === 5000 || th.kind === 'episode' || th.kind === 'season')) {
        var seasonsButton = document.createElement('button');
        seasonsButton.type = 'button'; seasonsButton.className = 'btn-secondary th-small';
        seasonsButton.textContent = 'Seasons';
        seasonsButton.addEventListener('click', function() { showSeasons(th.media_path, r.th.display_title || r.raw_title); });
        row.cells[1].appendChild(document.createElement('br'));
        row.cells[1].appendChild(seasonsButton);
      }
      cell(row, r.match === true ? 'accepted' : r.match === false ? 'rejected' : '');
      var jd = cell(row, '');
      if (th.media_path) {
        var allowed = authorizedPages.indexOf(th.media_path) >= 0;
        var toggle = document.createElement('button');
        toggle.type = 'button'; toggle.className = 'btn-secondary th-small';
        toggle.textContent = allowed ? 'Revoke' : 'Authorize';
        toggle.title = allowed ? 'Remove this content page from the authorized pages'
          : 'I have the right to download this content: authorize its TH page';
        toggle.addEventListener('click', function() { toggle.disabled = true; setAuthorized(th.media_path, !allowed); });
        jd.appendChild(toggle);
      }
      if (downloadsEnabled && th.media_path && authorizedPages.indexOf(th.media_path) >= 0 && r.category && r.relevance !== 'possible') {
        var send = document.createElement('button');
        send.type = 'button'; send.className = 'btn-secondary th-small'; send.textContent = 'Send';
        send.addEventListener('click', function() {
          send.disabled = true;
          api('/api/th/grab', {
            release_id: th.release_id, media_path: th.media_path, title: r.raw_title,
            category: r.category === 2000 ? 'movies' : 'shows', size: r.size, imdb_id: r.imdb_id
          }).then(function(data) {
            jd.textContent = '';
            if (!data.success) { jd.textContent = data.error || 'error'; return; }
            if (data.state === 'waiting') {
              var link = document.createElement('a');
              link.href = '/th/manual?package_id=' + encodeURIComponent(data.package_id);
              link.textContent = 'thank on TH, then retry';
              jd.appendChild(link);
            } else {
              jd.textContent = data.state === 'sent' ? 'sent' : 'failed: ' + (data.reason || '');
            }
          });
        });
        jd.appendChild(send);
      }
      body.appendChild(row);
  }

  var AVAILABILITY = {in_progress: 'in progress', complete: 'complete', unverified: 'not verified'};
  function line(parent, text, cls) {
    var p = document.createElement('p'); p.textContent = text;
    if (cls) p.className = cls;
    parent.appendChild(p); return p;
  }
  function showSeasons(mediaPath, label) {
    var box = $('th-seasons');
    box.hidden = false; box.textContent = '';
    line(box, 'Reading season details…');
    api('/api/th/seasons', {media_path: mediaPath}).then(function(data) {
      box.textContent = '';
      var head = document.createElement('h3'); head.textContent = 'Seasons — ' + (label || '');
      box.appendChild(head);
      if (!data.success) { line(box, data.error, 'th-bad'); return; }
      var d = data.details;
      if (d.series_in_progress) line(box, 'TH lists the series as in progress.');
      if (!d.seasons.length) line(box, 'The page names no season.');
      d.seasons.forEach(function(s) {
        var text = 'Season ' + s.season + ': ' + AVAILABILITY[s.availability] +
          (s.total ? ' — ' + s.published + ' of ' + s.total + ' episodes published' : '') +
          (s.conflict ? ' (the page states different counts)' : '') +
          ' — single episodes: not confirmed';
        line(box, text);
        d.versions.filter(function(v) { return v.season === s.season; }).forEach(function(v) {
          line(box, '• ' + v.title + (v.episode_size ? ' — ' + size(v.episode_size) + ' per episode' : ''), 'th-sub');
        });
      });
      var loose = d.versions.filter(function(v) { return v.season == null || !d.seasons.some(function(s) { return s.season === v.season; }); });
      loose.forEach(function(v) {
        line(box, '• ' + v.title + (v.episode_size ? ' — ' + size(v.episode_size) + ' per episode' : ''), 'th-sub');
      });
      d.progress.filter(function(p) { return !p.matches_stated_count; }).forEach(function(p) {
        line(box, 'Progress shown without a season: ' + (p.in_progress_label ? 'in progress' : '') +
          (p.total ? ' ' + p.published + ' of ' + p.total + ' episodes' : ''), 'th-sub');
      });
      (d.notes || []).forEach(function(n) { line(box, n, 'th-sub th-bad'); });
      line(box, 'Counts say how many episodes are published, not which ones. Sizes are per episode as TH states them.', 'th-note');
    });
  }

  function run(kind, page) {
    var path;
    if (kind === 'search') {
      var params = new URLSearchParams();
      params.set('q', $('th-q').value);
      ['imdb', 'category', 'season', 'episode'].forEach(function(key) {
        var value = $('th-' + key).value;
        if (value) params.set(key, value);
      });
      params.set('page', page);
      path = '/api/th/search?' + params.toString();
    } else {
      path = '/api/th/feed?category=' + kind + '&page=' + page;
    }
    last = {kind: kind, page: page};
    say('th-status', 'Reading TH…');
    api(path).then(function(data) {
      if (!data.success) { say('th-status', data.error, true); $('th-results').hidden = true; return; }
      render(data.result);
    });
  }

  $('th-search').addEventListener('click', function() { run('search', 1); });
  $('th-q').addEventListener('keydown', function(e) { if (e.key === 'Enter') run('search', 1); });
  $('th-feed-movies').addEventListener('click', function() { run('movies', 1); });
  $('th-feed-shows').addEventListener('click', function() { run('shows', 1); });
  $('th-prev').addEventListener('click', function() { if (last) run(last.kind, last.page - 1); });
  $('th-next').addEventListener('click', function() { if (last) run(last.kind, last.page + 1); });
  var card = $('th').closest('.inner');
  if (card) card.classList.add('th-wide');
  loadSettings();
})();
</script>
"""

_PAGE_STYLE = """
<style>
  .th { margin: 0 auto; text-align: left; }
  /* the shared card is 600px wide; the result table needs the desktop width */
  .inner:has(#th), .inner.th-wide { max-width: min(1400px, 100%); }
  .th-table td:first-child { word-break: break-word; min-width: 16rem; }
  .th-note { opacity: .8; font-size: .9em; }
  .th-box { margin: 12px 0; padding: 12px; border: 1px solid var(--border-color, #ccc); border-radius: 8px; }
  .th-box summary { cursor: pointer; font-weight: 600; }
  .th-grid { display: grid; grid-template-columns: 140px 1fr; gap: 8px 12px; align-items: center; margin-top: 8px; }
  .th-se { display: flex; gap: 8px; }
  .th-se input { width: 80px; }
  .th-actions { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .th-status { min-height: 1.2em; }
  .th-bad { color: #d9534f; }
  .th-table-wrap { overflow-x: auto; }
  .th-table { width: 100%; border-collapse: collapse; font-size: .85em; }
  .th-table th, .th-table td { padding: 4px 6px; border-bottom: 1px solid var(--border-color, #ddd); vertical-align: top; }
  .th-sub { opacity: .7; font-size: .85em; }
  .th-small { padding: 2px 8px; font-size: .85em; }
  @media (max-width: 600px) { .th-grid { grid-template-columns: 1fr; } }
</style>
"""
