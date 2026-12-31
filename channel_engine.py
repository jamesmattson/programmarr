#!/usr/bin/env python3
"""
channel_engine.py — Shared Tunarr channel resolution engine.

Pure, importable building blocks shared by create.py (CLI deploy), the live-channel
scheduler, and the recipe-preview endpoint. Every function is parameterized by
tunarr_url / plex_url / token — nothing here reads config.json or touches argv, so
it is safe to import into the FastAPI process. CLI-only concerns (config loading,
delete/create, argparse) stay in create.py.

No dependencies beyond the Python standard library.
"""

import base64
import hashlib
import json
import os
import re
import uuid
import urllib.error
import urllib.request


class ChannelEngineError(Exception):
    """Raised for unrecoverable engine conditions (e.g. no Plex source in Tunarr).

    Engine code must never call sys.exit() — it can run inside the long-lived
    FastAPI process. Callers (create.py main()) translate this into an exit.
    """


SHUFFLE_MAP = {
    "ordered": "ordered",
    "shuffle": "shuffle",
    "block":   "block",
}


# ── HTTP helpers ───────────────────────────────────────────────────────────────

def plex_headers(token, extra=None):
    """Headers for any Plex request. The token goes here, never in the URL: urllib
    repeats the URL in its error text, which reaches logs and API responses. Whitespace
    goes because a pasted line break would make the header's own error repeat the token."""
    return {"Accept": "application/json", "X-Plex-Token": "".join((token or "").split()),
            **(extra or {})}


def plex_get(base_url, token, path, timeout=60):
    req = urllib.request.Request(base_url + path, headers=plex_headers(token))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        print(f"  ! Plex HTTP {e.code} [{path[:60]}]")
        return None
    except Exception as e:
        print(f"  ! Plex error [{path[:60]}]: {e}")
        return None


# ── Tunarr auth ────────────────────────────────────────────────────────────────
# Tunarr gained optional HTTP basic auth on its API (tunarr #1865). Threading a
# credential parameter through every engine function that takes tunarr_url would
# touch ~20 signatures, so it lives here as module state instead — still no
# config.json read inside the engine (callers pass the values in).
# ponytail: one Tunarr per process. If Programmarr ever drives two at once, this
# becomes a per-url dict.
_TUNARR_AUTH = None


def _basic_auth(username, password):
    if not (username or password):
        return None
    return "Basic " + base64.b64encode(f"{username}:{password}".encode()).decode()


def set_tunarr_auth(username="", password=""):
    """Set (or clear, with blanks) the basic-auth credential for Tunarr calls."""
    global _TUNARR_AUTH
    _TUNARR_AUTH = _basic_auth(username, password)


def set_tunarr_auth_from_config(cfg):
    """Convenience for callers that already hold a loaded config dict."""
    set_tunarr_auth(cfg.get("tunarr_username", ""), cfg.get("tunarr_password", ""))


def tunarr_headers(extra=None, login=None):
    """Standard headers for any Tunarr request, including auth when configured.

    Every module that talks to Tunarr (engine, export, icons, status routes)
    goes through this so enabling auth can't half-work.

    login=(username, password) uses exactly that login (blanks = none) and never the
    saved one — for testing a typed URL, which may not be the saved Tunarr.
    """
    headers = {"Accept": "application/json", "User-Agent": "Programmarr"}
    auth = _TUNARR_AUTH if login is None else _basic_auth(*login)
    if auth:
        headers["Authorization"] = auth
    if extra:
        headers.update(extra)
    return headers


def api(tunarr_url, method, path, body=None, timeout=60, failure=None):
    """One Tunarr call: the decoded reply, or None if it failed.

    A failure is printed, unless the caller passes a dict as `failure`: then nothing is
    printed and the dict gets "message" and "status" (None when Tunarr never answered,
    so whether the call took effect is unknown).
    """
    def _failed(message, status=None):
        if failure is None:
            print(message)
        else:
            failure.update(message=message, status=status)

    url = tunarr_url + path
    data = json.dumps(body).encode() if body is not None else None
    headers = tunarr_headers()
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read()
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        raw = e.read().decode(errors="replace")
        _failed(f"  ! HTTP {e.code} [{method} {path}]: {raw[:200]}", e.code)
        return None
    except Exception as e:
        _failed(f"  ! Error [{method} {path}]: {e}")
        return None


def get_library_programs(tunarr_url, lib_id, timeout=120):
    """All programs in a Tunarr library. Handles both response shapes: a bare list
    (Tunarr before 2026.11) and the paged {total, result} wrapper (Tunarr #2423).
    Returns None on any failure — never a partial library, which would deploy
    half-empty channels — so callers keep their failed-library handling."""
    path = f"/api/media-libraries/{lib_id}/programs"
    first = api(tunarr_url, "GET", path, timeout=timeout)
    if first is None or isinstance(first, list):
        return first
    programs = list(first.get("result") or [])
    total = first.get("total", len(programs))
    while len(programs) < total:
        page = api(tunarr_url, "GET", f"{path}?offset={len(programs)}&limit=1000", timeout=timeout)
        if page is None:
            return None
        batch = page.get("result") or []
        if not batch:
            break
        programs.extend(batch)
    return programs


# ── Library indexing ───────────────────────────────────────────────────────────

def get_transcode_config(tunarr_url):
    configs = api(tunarr_url, "GET", "/api/transcode_configs") or []
    if not configs:
        return None
    # ponytail: index 0 unless config.json names one. Tunarr 1.3+ users commonly
    # have several (a 4K profile, a hardware profile) and silently picking the
    # wrong one produces channels their box can't play — so at minimum, say which.
    chosen = configs[0]
    if len(configs) > 1:
        print(f"  Note: {len(configs)} transcode configs in Tunarr; using "
              f"'{chosen.get('name', chosen.get('id'))}'")
    return chosen["id"]


def get_plex_source(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return next((s for s in sources if s.get("type") == "plex"), None)


def get_plex_sources(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return [s for s in sources if s.get("type") == "plex"]


# The media servers whose Tunarr libraries Programmarr reads. Tunarr returns the same
# program shape for every source type, so the scan doesn't care which one it reads —
# but a channel only ever plays from ONE of them (see build_library_index's `server`).
SERVER_TYPES = ("plex", "jellyfin")
SERVER_NAMES = {"plex": "Plex", "jellyfin": "Jellyfin"}


def get_jellyfin_sources(tunarr_url):
    sources = api(tunarr_url, "GET", "/api/media-sources") or []
    return [s for s in sources if s.get("type") == "jellyfin"]


def _sources_for(tunarr_url, server):
    # Plex goes through get_plex_sources so its callers (and the tests that stand in
    # for it) see exactly the calls they always did.
    return get_plex_sources(tunarr_url) if server == "plex" else get_jellyfin_sources(tunarr_url)


def configured_servers(cfg):
    """Which media servers are set up in Programmarr's config, in SERVER_TYPES order.

    Plex: any plex_servers entry (a LAN server may have no token), or the legacy
    plex_url + plex_token pair — the same rule as config_status and export.py. Jellyfin:
    both jellyfin_url and jellyfin_api_key. Pure — the caller passes the loaded config."""
    cfg = cfg or {}
    out = []
    if cfg.get("plex_servers") or (cfg.get("plex_url") and cfg.get("plex_token")):
        out.append("plex")
    if cfg.get("jellyfin_url") and cfg.get("jellyfin_api_key"):
        out.append("jellyfin")
    return out


def server_not_set_up_error(server, cfg):
    """A ChannelEngineError when Tunarr is to be read for `server` but that server isn't
    set up in Programmarr (a half-finished setup), else None. Says exactly what is
    missing rather than pointing the person at the other server."""
    if server in configured_servers(cfg):
        return None
    if server == "jellyfin":
        return ChannelEngineError(
            "Tunarr has a Jellyfin source, but Jellyfin isn't set up in Programmarr yet. "
            "Add jellyfin_url and jellyfin_api_key to Programmarr's config.json, then run again."
        )
    return ChannelEngineError(
        "Tunarr has a Plex source, but Plex isn't set up in Programmarr yet. "
        "Add plex_url and plex_token (or plex_servers) to Programmarr's config.json, then run again."
    )


def server_missing_error(server):
    """The error for a run whose server has no source in Tunarr. The fix is to add that
    server to Tunarr — never to read the other server's libraries instead."""
    name = SERVER_NAMES.get(server, server)
    return ChannelEngineError(
        f"Tunarr has no {name} media source. Add your {name} server to Tunarr first "
        f"(Settings -> Media Sources), then run Programmarr again. These channels play "
        f"only from {name}, so Programmarr won't use another server's libraries instead."
    )


_SETUP_KEYS = {"plex": "plex_url and plex_token (or plex_servers)",
               "jellyfin": "jellyfin_url and jellyfin_api_key"}


def run_server(cfg, requested=None):
    """Which media server ("plex" / "jellyfin") one run — an export, a compose, a
    deploy — is for. Each run is for ONE server.

    An explicit `requested` server wins when it is set up in `cfg`; a request for an
    unknown server, or one that isn't set up, raises ChannelEngineError. With nothing
    requested: Jellyfin when Jellyfin is the only server set up, otherwise Plex (both
    set up, or neither) — so a Plex user's runs never change. Pure."""
    if requested is not None and str(requested).strip():
        server = str(requested).strip().lower()
        if server not in SERVER_TYPES:
            raise ChannelEngineError(f"Unknown media server {requested!r}; expected one of "
                                     + ", ".join(SERVER_TYPES) + ".")
        if server not in configured_servers(cfg):
            name = SERVER_NAMES[server]
            raise ChannelEngineError(
                f"This run is for {name}, but {name} isn't set up in Programmarr yet. "
                f"Add {_SETUP_KEYS[server]} to Programmarr's config.json, then run again.")
        return server
    return "jellyfin" if configured_servers(cfg) == ["jellyfin"] else "plex"


def get_server_sources(tunarr_url, server):
    """ONE server's Tunarr media sources, raising the same error a library scan for that
    server would (see _pick_sources) when Tunarr has none."""
    return _pick_sources(tunarr_url, server)[1]


# ── Which server a channel plays from ────────────────────────────────────────────
# A channel carries "server": "jellyfin" when it plays from Jellyfin. A channel with no
# `server` key is a Plex channel, always — Plex channels are never tagged "plex", and
# nothing rewrites saved files to add tags. So every writer that creates a channel for
# a Jellyfin run must tag it, or it silently becomes a Plex channel.

def channel_server_tag(value):
    """The `server` value to store for a channel: "jellyfin", or None (no key) for Plex.
    "plex" is accepted and means no key. Anything else raises ValueError."""
    if value is None or value == "plex":
        return None
    if value == "jellyfin":
        return "jellyfin"
    raise ValueError(f"Unknown channel server {value!r}; expected \"jellyfin\" or none (Plex).")


def tag_channels(channels, server):
    """Mark freshly built channels as playing from `server`, in place: "server":
    "jellyfin" on each for a Jellyfin run; for a Plex run no key (a stray one is
    removed). Returns True if any channel changed — so a Plex run over untagged
    channels changes nothing."""
    tag = channel_server_tag(server)
    changed = False
    for ch in channels:
        if not isinstance(ch, dict):
            continue
        if tag:
            if ch.get("server") != tag:
                ch["server"] = tag
                changed = True
        elif "server" in ch:
            del ch["server"]
            changed = True
    return changed


EXPORT_SUMMARY_FILE = "export_summary.json"


def export_server(directory):
    """Which server the last export in `directory` read: "jellyfin" when its
    export_summary.json records it, "plex" for a summary without a `server` key (a Plex
    export records nothing), or None when there's no readable summary."""
    try:
        with open(os.path.join(directory, EXPORT_SUMMARY_FILE), encoding="utf-8") as f:
            summary = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(summary, dict):
        return None
    return "jellyfin" if summary.get("server") == "jellyfin" else "plex"


def get_tunarr_version(tunarr_url):
    """Tunarr's self-reported version string, or None if it won't say.

    Diagnostics only — never gate on this. See _endpoint_status for why.
    """
    v = api(tunarr_url, "GET", "/api/version")
    if isinstance(v, dict):
        return v.get("tunarr") or None
    return None


def _endpoint_status(tunarr_url, path, timeout=10):
    """HTTP status code for a bare GET, or None if the host didn't answer.

    Used only on error paths, to tell "this Tunarr does not HAVE this endpoint"
    (404) from "the call failed" — which api() flattens into the same None.
    """
    try:
        req = urllib.request.Request(tunarr_url + path, headers=tunarr_headers())
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except Exception:
        return None


def _version_suffix(tunarr_url):
    v = get_tunarr_version(tunarr_url)
    return f" (Tunarr reports version {v}.)" if v else ""


def _no_supported_source_error(tunarr_url, server=None):
    """Build an honest error for a Tunarr with no source Programmarr can read.

    Tunarr also supports emby/local sources, which Programmarr can't read — but
    telling those users "No Plex source found" reads like a broken Plex connection
    and sends them debugging the wrong thing. Name what was actually there.

    With `server` ("plex"/"jellyfin"), the run needs that one server: if Tunarr
    answered and simply has none of it, say to add it (server_missing_error).
    """
    sources = api(tunarr_url, "GET", "/api/media-sources")
    if sources is None:
        # Capability detection rather than a version gate: a missing endpoint is
        # the thing that actually breaks us, and it's directly observable —
        # guessing a minimum version number would be less accurate, not more.
        status = _endpoint_status(tunarr_url, "/api/media-sources")
        if status == 404:
            return ChannelEngineError(
                "This Tunarr does not have the /api/media-sources endpoint, which "
                "Programmarr needs to read your libraries. That endpoint arrived in "
                "Tunarr 1.x, so this server is most likely too old — please update "
                "Tunarr." + _version_suffix(tunarr_url)
            )
        if status in (401, 403):
            # We know exactly what's wrong here, so don't make them check three
            # things. Distinguish "you set no credentials" from "yours are wrong".
            if _TUNARR_AUTH:
                return ChannelEngineError(
                    f"Tunarr rejected the username and password ({status}). Check "
                    "tunarr_username / tunarr_password in Settings -> Connections."
                )
            return ChannelEngineError(
                f"This Tunarr requires a username and password ({status}), and none "
                "are configured. Set tunarr_username / tunarr_password in "
                "Settings -> Connections."
            )
        return ChannelEngineError(
            "Could not read media sources from Tunarr — check that tunarr_url is "
            "correct and Tunarr is reachable (and that Tunarr basic auth, if you "
            "enabled it, is configured in Programmarr's settings)."
            + _version_suffix(tunarr_url)
        )
    if not sources:
        return ChannelEngineError(
            f"Tunarr has no media sources configured. Add your {SERVER_NAMES.get(server, 'Plex')} "
            "server in Tunarr first (Settings -> Media Sources), then run Programmarr."
        )
    if server == "jellyfin":
        return server_missing_error(server)
    # A Plex run (server "plex" or none named) keeps the message Plex users always got.
    found = sorted({s.get("type", "unknown") for s in sources})
    return ChannelEngineError(
        "Programmarr currently requires a Plex-backed Tunarr source. "
        f"Found: {', '.join(found)}. Emby and local-folder sources are not supported."
    )


# ── Library index ──────────────────────────────────────────────────────────────
#
# Two views of the same scan:
#   - movie_map / show_map: keyed by TITLE (what a person types). One entry per title,
#     so two things sharing a title collapse into one — fine for typing, useless for
#     telling The Office US from UK, or the two Aladdins, apart.
#   - id_index: keyed by each item's own unique numbers. Nothing collapses, because
#     no two different movies/shows share a number. This is what saved channels use.
#
# An item's numbers ("ids"): TMDB (the outside movie/TV database — survives a rename
# or a Plex re-add), Plex's own id, and Tunarr's own id. Items no public database
# knows about (home recordings, say) have only the last two, which is why both are kept.

_ID_PRIORITY = ("tmdb", "plex", "tunarr")
# Jellyfin items also keep their IMDb number. Plex items deliberately don't (Tunarr
# sends one for them too): adding it would change every Plex user's saved channels.
_JELLYFIN_ID_PRIORITY = ("tmdb", "imdb", "jellyfin", "tunarr")
_ID_PRIORITY_FOR = {"plex": _ID_PRIORITY, "jellyfin": _JELLYFIN_ID_PRIORITY}
# Every id the index is keyed by, in any server's priority order.
_ALL_ID_SOURCES = ("tmdb", "imdb", "plex", "jellyfin", "tunarr")


def _identifier_map(obj):
    """{'tmdb': '2316', 'plex': '110865', ...} from a Tunarr item's `identifiers` list.
    A Tunarr that doesn't send the list (older versions) just yields {}."""
    out = {}
    for ident in (obj or {}).get("identifiers") or []:
        kind, value = ident.get("type"), ident.get("id")
        if kind and value and kind not in out:
            out[kind] = str(value)
    return out


def _ids_for(obj, tunarr_id, server="plex"):
    ids = _identifier_map(obj)
    if ids.get(server):
        # A server's own ids are only unique per server; two servers can reuse a number.
        ids[server] = f"{obj.get('mediaSourceId', '')}:{ids[server]}"
    if tunarr_id:
        ids["tunarr"] = str(tunarr_id)
    # Keep only the numbers we actually look things up by, so what gets saved into a
    # channel stays small.
    return {s: ids[s] for s in _ID_PRIORITY_FOR[server] if s in ids}


def _movie_item(p, server="plex"):
    prog = p.get("program", {})
    return {"type": "Movie", "title": prog.get("title", ""), "programs": [p],
            "ids": _ids_for(prog, p.get("id") or prog.get("uuid"), server), "year": prog.get("year")}


def _show_item(show, show_id, server="plex"):
    return {"type": "TV", "title": show.get("title", ""), "showId": show_id, "programs": [],
            "ids": _ids_for(show, show_id, server), "year": show.get("year")}


def _best_copy(items):
    """Several library copies of the SAME thing (an HD and a 4K library, say): keep the
    one with the most playable programs, so a dead copy never shadows the real one."""
    return max(items, key=lambda it: _playable_count(it["programs"]))


def _build_id_index(movie_items, show_items):
    kinds = {"movie": movie_items, "show": show_items}
    by_id = {"movie": {}, "show": {}}
    for kind, items in kinds.items():
        for item in items:
            for source in _ALL_ID_SOURCES:
                value = item["ids"].get(source)
                if value:
                    by_id[kind].setdefault((source, value), []).append(item)
        for key, items_for_key in by_id[kind].items():
            by_id[kind][key] = _best_copy(items_for_key)

    # Plex's own answer about a collection carries a bare ratingKey, with no idea which
    # Tunarr media source it belongs to — so also index Plex ids without that prefix.
    by_plex_rating = {"movie": {}, "show": {}}
    for kind in by_id:
        for (source, value), item in by_id[kind].items():
            if source == "plex":
                by_plex_rating[kind].setdefault(value.split(":", 1)[-1], []).append(item)
    by_title = {"movie": {}, "show": {}}
    for kind, items in kinds.items():
        for item in items:
            key = item["title"].lower().strip()
            if key:
                by_title[kind].setdefault(key, []).append(item)
    return {"by_id": by_id, "all": kinds, "by_plex_rating": by_plex_rating, "by_title": by_title}


def find_by_plex_id(kind, plex_id, id_index):
    """The library item with this bare Plex ratingKey, or None. Also None when two
    different Plex servers both have that number — better to say "don't know" than to
    pick one; the caller falls back to title + year."""
    found = id_index["by_plex_rating"].get(kind, {}).get(str(plex_id), [])
    return found[0] if len(found) == 1 else None


def _pick_sources(tunarr_url, server):
    """(server, sources) for one scan. Every index holds ONE server's copies.

    `server` given: only that server's sources; none in Tunarr is an error saying to add
    it — never a read of the other server's libraries. `server` None: strictly Plex,
    with exactly the Tunarr calls and errors it had before Jellyfin support — a channel
    with no server is a Plex channel and never gets Jellyfin copies.

    /api/media-sources is asked at most twice: once for the sources, and once more only
    when building the error (as before Jellyfin support)."""
    if server is not None:
        if server not in SERVER_TYPES:
            raise ChannelEngineError(f"Unknown media server {server!r}; expected one of "
                                     + ", ".join(SERVER_TYPES) + ".")
        sources = _sources_for(tunarr_url, server)
        if not sources:
            raise _no_supported_source_error(tunarr_url, server)
        return server, sources
    sources = get_plex_sources(tunarr_url)
    if not sources:
        raise _no_supported_source_error(tunarr_url)
    return "plex", sources


def _scan_tunarr_library(tunarr_url, server=None):
    """One pass over every enabled movie and TV library of ONE server's Tunarr sources
    (see _pick_sources). Builds both the by-title maps and the raw items the id index is
    made from, so a library is fetched once. Also returns which server it read."""
    server, sources = _pick_sources(tunarr_url, server)

    movie_map = {}
    movie_items = []      # every movie, one entry each — never merged by title
    # title-key -> {title, by_lib: {lib_id: {showId, programs}}}
    # Collected across ALL of this server's sources before picking the best copy per show.
    tv_candidates = {}
    shows_by_uuid = {}    # every distinct show by its own Tunarr id — never merged by title
    # api() reports every failure as None, and treating that as "no programs"
    # turns an outage into a silent empty index — which downstream looks like a
    # library with no content and would deploy channels with nothing on them.
    failed_libs = []
    attempted_libs = 0

    def _fetch(lib, source_name):
        nonlocal attempted_libs
        programs = get_library_programs(tunarr_url, lib["id"])
        if programs is None:
            failed_libs.append(f"{source_name}/{lib.get('name', lib['id'])}")
            return None
        attempted_libs += 1
        return programs

    def _index_movies(programs):
        for p in programs:
            title = p.get("program", {}).get("title", "")
            if title:
                key = title.lower().strip()
                if key not in movie_map:
                    movie_map[key] = p
            movie_items.append(_movie_item(p, server))

    for source in sources:
        source_name = source.get("name", SERVER_NAMES[server])
        libs = source.get("libraries", [])
        # A Plex server can expose MULTIPLE movie or shows libraries (e.g. 'TV Shows' AND
        # 'Cartoons'). Index every enabled one of each kind across all sources — picking only
        # the first source/library silently drops whole libraries.
        movie_libs = [l for l in libs if l.get("mediaType") in ("movie", "movies") and l.get("enabled")]
        tv_libs    = [l for l in libs if l.get("mediaType") == "shows"              and l.get("enabled")]

        if movie_libs:
            print(f"  Indexing movies ({source_name})...")
            for lib in movie_libs:
                programs = _fetch(lib, source_name)
                if programs is not None:
                    _index_movies(programs)

        if tv_libs:
            print(f"  Indexing TV shows ({source_name})...")
            for lib in tv_libs:
                programs = _fetch(lib, source_name)
                if programs is None:
                    continue
                for p in programs:
                    prog = p.get("program", {})
                    show = prog.get("show", {})
                    show_id = show.get("uuid") or prog.get("showId")
                    title = show.get("title", "")
                    if not show_id or not title:
                        continue
                    key = title.lower().strip()
                    c = tv_candidates.setdefault(key, {"title": title, "by_lib": {}})
                    entry = c["by_lib"].setdefault(lib["id"], {"showId": show_id, "programs": []})
                    entry["programs"].append(p)

                    item = shows_by_uuid.get(show_id)
                    if item is None:
                        item = shows_by_uuid[show_id] = _show_item(show, show_id, server)
                    item["programs"].append(p)

    return (movie_map, movie_items, tv_candidates, list(shows_by_uuid.values()), failed_libs,
            attempted_libs, server)


def _check_failed_libs(failed_libs, attempted_libs):
    if failed_libs and attempted_libs == 0:
        raise ChannelEngineError(
            "Could not read any library from Tunarr (" + ", ".join(failed_libs) + "). "
            "Tunarr answered, but every library request failed — check that Tunarr is "
            "healthy and finished scanning. Refusing to continue with an empty index."
        )
    if failed_libs:
        print(f"  ! WARNING: {len(failed_libs)} librar"
              f"{'y' if len(failed_libs) == 1 else 'ies'} could not be read and "
              f"{'is' if len(failed_libs) == 1 else 'are'} missing from this index: "
              + ", ".join(failed_libs))
        print("  ! Channels built now may be missing content from those libraries.")


def _collapse_show_map(tv_candidates):
    """For each show TITLE pick the single copy (across all sources/libraries) with the
    most PLAYABLE episodes, so a dead duplicate never shadows the real one or inflates
    the live-channel diff into churn. Two different shows sharing a title collapse into
    one here — use the id index (library_id_index) when that matters."""
    show_map = {}
    def _playable(entry):
        return sum(1 for p in entry["programs"] if p.get("program", {}).get("state") != "missing")
    for key, c in tv_candidates.items():
        best = max(c["by_lib"].values(), key=_playable)
        show_map[key] = {"title": c["title"], "showId": best["showId"], "programs": best["programs"]}
    return show_map


class LibraryIndex(tuple):
    """(movie_map, show_map) — exactly what build_library_index has always returned, so
    `movie_map, show_map = build_library_index(url)` keeps working everywhere — with the
    id index from the same scan riding along as `.id_index`. Read it through
    library_id_index(), which also copes with a plain 2-tuple (None = title-only).

    `.server` is the media server ("plex" / "jellyfin") every copy in this index came
    from — an index never mixes servers. Read it through library_server()."""

    def __new__(cls, movie_map, show_map, id_index=None, server=None):
        obj = super().__new__(cls, (movie_map, show_map))
        obj.id_index = id_index
        obj.server = server
        return obj

    def __reduce__(self):
        # tuple's default reduce calls __new__ with only the tuple, which lacks show_map —
        # so pickle, copy.copy and deepcopy all failed. Rebuild from all the parts.
        return (type(self), (self[0], self[1], self.id_index, self.server))


def library_id_index(library_index):
    """The id index carried by a build_library_index result, or None when there isn't
    one (a plain (movie_map, show_map) tuple) — None means title-only matching."""
    return getattr(library_index, "id_index", None)


def library_server(library_index):
    """Which media server ("plex" / "jellyfin") a build_library_index result's copies
    all came from, or None when it doesn't say (a plain 2-tuple)."""
    return getattr(library_index, "server", None)


def build_library_index(tunarr_url, server=None):
    """Index ONE media server's Tunarr libraries.

    `server` ("plex" / "jellyfin"): only that server's copies — a channel never plays
    another server's. Tunarr having no source for it raises, telling the person to add
    it. None: strictly Plex, exactly as before Jellyfin support — see _pick_sources."""
    movie_map, movie_items, tv_candidates, show_items, failed_libs, attempted_libs, server = \
        _scan_tunarr_library(tunarr_url, server)
    _check_failed_libs(failed_libs, attempted_libs)
    print(f"  Indexed {len(movie_map)} movies")
    show_map = _collapse_show_map(tv_candidates)
    print(f"  Indexed {len(show_map)} TV shows")
    return LibraryIndex(movie_map, show_map, _build_id_index(movie_items, show_items), server)


def build_library_index_with_ids(tunarr_url, server=None):
    """build_library_index unpacked as (movie_map, show_map, id_index)."""
    index = build_library_index(tunarr_url, server)
    return index[0], index[1], library_id_index(index)


def channel_server(channel):
    """The media server a saved channel plays from: "plex" for a channel with no
    `server` key (always — whatever else is set up), else its tag ("jellyfin"). An
    unknown tag is returned as is, so building an index for it fails loudly instead of
    quietly reading Plex."""
    tag = channel.get("server") if isinstance(channel, dict) else None
    return "plex" if tag in (None, "plex") else tag


def servers_of(channels):
    """The servers these channels play from, Plex first — one index each."""
    found = {channel_server(ch) for ch in channels or []}
    return sorted(found, key=lambda s: (SERVER_TYPES.index(s) if s in SERVER_TYPES else
                                        len(SERVER_TYPES), str(s)))


# ── A run for one server keeps the other server's channels ─────────────────────────
# Shared by the CLI scripts (programmarr.py, generate_no_ai.py,
# generate_from_collections.py): whatever they write or deploy for `server`, every
# channel of another server stays in channels.json, keeps its number and is protected
# in Tunarr. For a Plex-only channels.json there is nothing to keep, so nothing changes.

def parse_channel_text(raw):
    """Parse channel definitions in every form the CLI accepts. Pure; returns
    (form, value, bad_lines):

      ("json", parsed, [])        — the text is JSON (an object, a bare array, …)
      ("jsonl", channels, bad)    — one channel object per line; only lines starting
                                    with "{" count, and only objects with a "number"
                                    are channels; `bad` lists the 1-based lines skipped
      (None, [], bad)             — neither form yields a channel
    """
    try:
        return "json", json.loads(raw), []
    except ValueError:
        pass
    channels, bad_lines = [], []
    for i, line in enumerate(raw.splitlines(), 1):
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad_lines.append(i)
            continue
        if isinstance(obj, dict) and "number" in obj:
            channels.append(obj)
        else:
            bad_lines.append(i)
    return ("jsonl" if channels else None), channels, bad_lines


def read_channel_record(path):
    """The channels saved in the channels.json at `path`, read without changing the file:
    [] when there is no file (or it is blank). Any form parse_channel_text accepts counts
    — a channels object, a bare array, or JSONL (one channel per line).

    A file none of those forms can parse raises ChannelEngineError instead of reading as
    empty: a run must know which of the other server's channels to keep."""
    if not os.path.exists(path):
        return []
    unreadable = (f"{os.path.basename(path)} can't be read ({{why}}). Fix it or remove it, "
                  f"then run again: Programmarr must know which of your other media "
                  f"server's channels to keep.")
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except (OSError, ValueError) as e:
        raise ChannelEngineError(unreadable.format(why=e))
    if not raw.strip():
        return []
    form, value, _bad = parse_channel_text(raw)
    if form is None:
        raise ChannelEngineError(unreadable.format(why="not JSON, and no channel lines"))
    if form == "json" and isinstance(value, dict):
        # One line of JSONL is also a JSON object: a lone channel, not an empty record.
        value = value["channels"] if "channels" in value else (
            [value] if "number" in value else [])
    if not isinstance(value, list):
        return []
    return [ch for ch in value if isinstance(ch, dict)]


def channels_to_keep(channels, server):
    """The channels a run for `server` must leave alone: those of any other server."""
    return [ch for ch in channels or [] if channel_server(ch) != server]


def numbers_in_use(channels):
    """The int channel numbers `channels` hold."""
    used = set()
    for ch in channels or []:
        num = ch.get("number") if isinstance(ch, dict) else None
        if isinstance(num, int):
            used.add(num)
    return used


def renumber_clear_of(channels, taken):
    """Move each channel whose number is in `taken` to the lowest number above it that
    neither `taken` nor any of `channels` uses, in place. Returns [(old, new), ...] for
    the channels moved; nothing moves when nothing collides."""
    taken = set(taken)
    occupied = taken | numbers_in_use(channels)
    moved = []
    for ch in channels:
        num = ch.get("number")
        if not (isinstance(num, int) and num in taken):
            continue
        new = num + 1
        while new in occupied:
            new += 1
        ch["number"] = new
        occupied.add(new)
        moved.append((num, new))
    return moved


# The kept-channels sidecar. The CLI's AI path has the user save LLM output over
# channels.json; for that window the other server's channels are written to
# channels.kept.json next to it (gitignored via channels*.json), so a failed import or a
# Ctrl+C can't lose them. Every keep decision reads it until channels.json holds those
# channels again. Only a run that has channels to keep ever writes one.

KEPT_SIDECAR = "channels.kept.json"


def kept_sidecar_path(record_path):
    return os.path.join(os.path.dirname(record_path) or ".", KEPT_SIDECAR)


def kept_with_sidecar(record, sidecar, server):
    """Pure: the channels a run for `server` keeps — the record's other-server channels,
    plus the sidecar's other-server channels on numbers none of those already holds."""
    kept = channels_to_keep(record, server)
    held = numbers_in_use(kept)
    for ch in channels_to_keep(sidecar, server):
        num = ch.get("number")
        if num not in held:
            kept.append(ch)
            held.add(num)
    return kept


def _parked_key(ch):
    return ch.get("number"), channel_server(ch)


def merge_parked(parked, kept):
    """Pure: the sidecar after parking `kept` on top of what it already holds. Nothing
    already parked is dropped — whatever server it belongs to — only replaced by the
    entry of `kept` with the same number and server."""
    fresh = {_parked_key(ch) for ch in kept}
    merged = [ch for ch in parked or [] if _parked_key(ch) not in fresh] + list(kept)
    return sorted(merged, key=lambda c: (c.get("number") or 0, channel_server(c)))


def sidecar_leftover(sidecar, record, server, rebuilt=True):
    """Pure: what the sidecar must still hold after a run for `server` wrote `record`.

    Another server's entry goes once `record` holds that server's channel on its number
    (it is back, or the record's own channel there wins, as in kept_with_sidecar).
    `server`'s own entries go when the run `rebuilt` all of `server`'s channels (an AI
    import, generate_no_ai, a full wipe: they are superseded); after a partial write
    (collections, a web Add/Edit deploy) only one `record` holds unchanged goes — a new
    channel that took its number doesn't make it vanish."""
    present = {_parked_key(ch) for ch in record or []}
    record = list(record or [])

    def settled(ch):
        if channel_server(ch) != server:
            return _parked_key(ch) in present
        return rebuilt or ch in record
    return [ch for ch in sidecar or [] if not settled(ch)]


def read_kept_sidecar(record_path):
    """The sidecar's channels ([] when there is none); unreadable raises, as for the record."""
    return read_channel_record(kept_sidecar_path(record_path))


def write_kept_sidecar(record_path, channels):
    with open(kept_sidecar_path(record_path), "w", encoding="utf-8") as f:
        json.dump({"channels": channels}, f, indent=2, ensure_ascii=False)


def park_kept_channels(record_path, kept):
    """Park `kept` in the sidecar, merged into what it already holds (merge_parked)."""
    write_kept_sidecar(record_path, merge_parked(read_kept_sidecar(record_path), kept))


def settle_kept_sidecar(record_path, record, server, rebuilt=True):
    """After a run for `server` wrote `record` to `record_path`: shrink the sidecar to
    sidecar_leftover, deleting it when nothing is left. No sidecar: nothing happens."""
    path = kept_sidecar_path(record_path)
    if not os.path.exists(path):
        return
    leftover = sidecar_leftover(read_channel_record(path), record, server, rebuilt)
    if leftover:
        write_kept_sidecar(record_path, leftover)
    else:
        os.remove(path)


# ── Channels in Tunarr that nothing here recorded ──────────────────────────────────
# The CLI and the web app may keep separate records, a run can be killed before it saves
# one, and people make channels by hand. So before a wipe, a channel no record names is
# looked at in Tunarr itself, and kept unless it plays only from the run's own server.

def _read_for_wipe(tunarr_url, path, what, shape, timeout=60):
    """One Tunarr read a wipe depends on: raises unless the reply is a `shape`."""
    failure = {}
    try:
        reply = api(tunarr_url, "GET", path, timeout=timeout, failure=failure)
    except ValueError as e:         # tunarr_url is missing or isn't a URL
        reply, failure = None, {"message": str(e)}
    if not isinstance(reply, shape):
        why = failure.get("message", "").strip(" !")
        raise ChannelEngineError(
            f"Could not read {what} from Tunarr{f' ({why})' if why else ''}, so Programmarr "
            f"can't tell which channels play from another media server")
    return reply


def _plays_own(programming, sources):
    """Pure: does a channel play anything from the media source ids `sources`?"""
    return any((p.get("program") or {}).get("mediaSourceId") in sources
               for p in programming["programs"].values())


def _plays_from_elsewhere(programming, own_sources):
    """Pure: does a channel (its GET /programming reply) play anything that isn't known to
    come from the media source ids `own_sources`? No programs, or only flex: False.

    `programs` holds every program that airs, those from custom shows included. One
    whose source Tunarr no longer knows is missing there, and unless it is from a custom
    show from `lineup` too, which is then shorter than `totalPrograms`. A redirect plays
    another channel, whatever that is."""
    programs, lineup = programming["programs"], programming["lineup"]
    if any((p.get("program") or {}).get("mediaSourceId") not in own_sources
           for p in programs.values()):
        return True
    if any(item.get("type") != "flex" and item.get("id") not in programs for item in lineup):
        return True
    return (programming.get("totalPrograms") or 0) > len(lineup)


def _starts_with_own(tunarr_url, channel_id, own_sources):
    """Is the one program Tunarr names for this channel from `own_sources`? A tiny read, so a
    recorded channel rarely needs the full one. False also when it fails or reads oddly."""
    try:
        reply = api(tunarr_url, "GET", f"/api/channels/{channel_id}/programs?limit=1", failure={})
        return reply["result"][0]["mediaSourceId"] in own_sources
    except (KeyError, IndexError, TypeError, ValueError):
        return False


def unrecorded_to_keep(tunarr_url, server, recorded, from_ch=None, protected=(), timeout=60):
    """The Tunarr channels a wipe for `server` must keep although no record says they are
    another server's: those playing from any server but `server` (_plays_from_elsewhere), as
    [{number, name, known}]. `known`: Tunarr names another server that it plays from.

    An entry of `recorded` with a channel's number and name makes it this run's to wipe, but
    only if it plays something from `server`, or nothing: the entry may be for a channel that
    was never deployed, and only share its number and name with another server's. The other
    servers' recorded channels must be `protected`: those numbers, and channels below
    `from_ch`, aren't deleted anyway, so they aren't looked at. Raises ChannelEngineError if
    Tunarr can't be read: the caller must then delete nothing.

    Easy on Tunarr, since one channel's programming can be about 1 MB: nothing more is read
    when all its media sources are `server`'s type, and otherwise only the channels in
    question are, one at a time, recorded ones with a tiny read first. `timeout` is for the
    first request only."""
    sources = _read_for_wipe(tunarr_url, "/api/media-sources", "the media sources", list, timeout)
    own = {s.get("id") for s in sources if s.get("type") == server}
    if len(own) == len(sources):
        return []
    others = {s.get("id") for s in sources} - own
    keep = []
    for ch in _read_for_wipe(tunarr_url, "/api/channels", "the channel list", list):
        number, name = ch.get("number", 0), ch.get("name")
        if (from_ch is not None and number < from_ch) or number in protected:
            continue
        is_recorded = any(r.get("number") == number and same_channel_name(r.get("name"), name)
                          for r in recorded)
        if is_recorded and _starts_with_own(tunarr_url, ch["id"], own):
            continue
        what = f"channel #{number} {name}"
        programming = _read_for_wipe(
            tunarr_url, f"/api/channels/{ch['id']}/programming", what, dict)
        if not (isinstance(programming.get("programs"), dict)
                and isinstance(programming.get("lineup"), list)):
            raise ChannelEngineError(f"Could not make out what {what} plays in Tunarr")
        if _plays_from_elsewhere(programming, own) and not (
                is_recorded and _plays_own(programming, own)):
            keep.append({"number": number, "name": name,
                         "known": _plays_own(programming, others)})
    return keep


def unrecorded_note(keep):
    """What tells the user which channels unrecorded_to_keep kept, and why."""
    lines = []
    for known, why in ((True, "that play from another media server, though channels.json "
                              "doesn't say so"),
                       (False, "because Tunarr doesn't say which media server everything on them "
                               "plays from")):
        chs = [f"#{c['number']} {c['name']}" for c in keep if c["known"] is known]
        if chs:
            lines.append(f"Keeping {len(chs)} channel(s) {why}: {', '.join(chs)}")
    return "\n".join(lines)


def unrecorded_numbers(tunarr_url, server, recorded, start, protected=()):
    """For numbering new channels from `start` up: (the numbers unrecorded_to_keep keeps, a
    line to show or None). Building a lineup works without Tunarr, so a failed read is only
    a warning here; the deploy looks again and stops if it can't."""
    if not tunarr_url:
        return set(), None
    try:
        keep = unrecorded_to_keep(tunarr_url, server, recorded, start, protected, timeout=10)
    except ChannelEngineError as e:
        return set(), f"WARNING: {e}. New channels may get a number one of those has."
    return numbers_in_use(keep), unrecorded_note(keep) if keep else None


def build_index_for_server(tunarr_url, server, cfg=None):
    """build_library_index for the channels of ONE server (see channel_server).

    Plex makes exactly the call it always did (`build_library_index(tunarr_url)`), so a
    Plex user's Tunarr calls and errors don't change. Any other server reads only its
    own sources and raises when Tunarr has none — never falling back to Plex. With `cfg`
    (the loaded config) a Jellyfin index also refuses when Jellyfin isn't set up in
    Programmarr (server_not_set_up_error)."""
    if server == "plex":
        return build_library_index(tunarr_url)
    if cfg is not None:
        err = server_not_set_up_error(server, cfg)
        if err is not None:
            # Refuse before any library read (a full scan only to refuse would stall
            # Tunarr). Asking for the sources first keeps the message true: no source in
            # Tunarr raises "add it to Tunarr"; otherwise it's the not-set-up error.
            _pick_sources(tunarr_url, server)
            raise err
    return build_library_index(tunarr_url, server)


def find_by_title(title, id_index, kind=None):
    """Every distinct movie/show whose title is exactly `title` (case-insensitive) —
    for the Add box, which has to ask "which one?" when there is more than one.

    Two library copies of the same thing (an HD and a 4K library) count as one; the
    playable copy is returned. Movies first, then shows, oldest first."""
    want = (title or "").lower().strip()
    if not want:
        return []
    found = []
    for k in ((kind,) if kind else ("movie", "show")):
        groups = {}
        by_title = id_index.get("by_title")
        pool = (by_title[k].get(want, []) if by_title is not None
                else [it for it in id_index["all"].get(k, []) if it["title"].lower().strip() == want])
        for item in pool:
            identity = item["ids"].get("tmdb") or item["ids"].get("tunarr") or id(item)
            groups.setdefault(identity, []).append(item)
        picked = [_best_copy(items) for items in groups.values()]
        found += sorted(picked, key=lambda it: (it.get("year") or 0, it["title"]))
    return found


def entry_for_item(item):
    """The channel entry that pins exactly this item: the developer's own typed ref plus
    the item's year and numbers."""
    kind = "movie" if item["type"] == "Movie" else "show"
    entry = {kind: item["title"], "ids": item["ids"]}
    if item.get("year"):
        entry["year"] = item["year"]
    return entry


def _find_ambiguity(title, kind, movie_map, show_map, id_index):
    """If `title` (optionally limited to a movie/show) names more than one thing in the
    library, describe the choice: the options — each with its ready-to-save pinned entry —
    and which one the channel plays right now (title lookups keep only one)."""
    options = find_by_title(title, id_index, kind)
    if len(options) < 2:
        return None
    playing = resolve_title(title, movie_map, show_map, kind=kind)
    current = None
    if playing:
        playing_id = playing["showId"] if playing["type"] == "TV" else playing["programs"][0].get("id")
        current = next((i for i, o in enumerate(options) if o["ids"].get("tunarr") == str(playing_id)), None)
    return {
        "label": title, "kind": kind, "current": current,
        "options": [{"kind": "movie" if o["type"] == "Movie" else "show", "title": o["title"],
                     "year": o.get("year"), "entry": entry_for_item(o)} for o in options],
    }


def _confirmed_by_id(saved_ids, item):
    """True when one of the entry's saved ids still names this exact item — i.e. the item
    was found through an id, not through a title + year fallback."""
    return any(v and item["ids"].get(s) == str(v) for s, v in (saved_ids or {}).items())


# Display caps for a review: a collection with 300 unsynced members shouldn't become a
# 300-line warning. The true counts are always kept.
REVIEW_MAX_MISSING = 25
REVIEW_MAX_AMBIGUOUS = 50


def summarize_report(report):
    """A resolve_content `report` shaped for a screen: counts plus capped lists. Pure — no
    timestamp, nothing written. A clean report gives all zeros."""
    report = report or {}
    missing = report.get("missing", [])
    ambiguous = report.get("ambiguous", [])
    return {
        "missing_count": len(missing),
        "missing": [{"label": str(m["label"])[:120], "why": m["why"]}
                    for m in missing[:REVIEW_MAX_MISSING]],
        "healed_count": len(report.get("healed", [])),
        "ambiguous_count": len(ambiguous),
        "ambiguous": ambiguous[:REVIEW_MAX_AMBIGUOUS],
    }


def apply_healed(content, healed):
    """A channel's content with each entry that resolve_content re-found through a backup
    id (report["healed"]) refreshed to the item's current numbers, year and title —
    so the next resolve matches on the first number again instead of healing every time.
    An entry that is no longer exactly what was resolved (the person edited the channel in
    between) is left alone."""
    by_entry = {json.dumps(h["entry"], sort_keys=True): h for h in healed}
    out = []
    for entry in content:
        h = by_entry.get(json.dumps(entry, sort_keys=True)) if isinstance(entry, dict) else None
        if h is None:
            out.append(entry)
            continue
        new = dict(entry)
        new[h["kind"]] = h["title"]
        new["ids"] = h["ids"]
        if h.get("year"):
            new["year"] = h["year"]
        out.append(new)
    return out


def _id_priority_of(ids):
    """The order a saved entry's ids are tried in. Only Jellyfin entries carry a
    `jellyfin` or `imdb` id; anything else is tried exactly as before Jellyfin support."""
    if ids.get("jellyfin") or (ids.get("imdb") and not ids.get("plex")):
        return _JELLYFIN_ID_PRIORITY
    return _ID_PRIORITY


def resolve_by_ids(kind, ids, title, year, id_index):
    """Find the exact movie/show a saved channel entry means — without guessing.

    `kind` is "movie" or "show"; `ids` is the entry's saved numbers ({'tmdb': ..,
    'plex': .., 'tunarr': ..}). Numbers are tried in priority order (TMDB, Plex, Tunarr;
    for a Jellyfin entry TMDB, IMDb, Jellyfin, Tunarr).
    If the first one stopped matching (a re-match changed it) but a spare still finds
    the item, that's a heal: the caller gets the item's current numbers to re-save.
    As a last resort the saved title + year may name exactly one item of that kind.

    Returns (item, status, current_ids):
      "ok"        the first saved number matched
      "healed"    a spare number, or title + year, matched — re-save current_ids
      "ambiguous" title + year fit more than one different item — ask the person
      "missing"   nothing matched
    """
    by_id = id_index["by_id"].get(kind, {})
    tried = [s for s in _id_priority_of(ids) if ids.get(s)]
    for n, source in enumerate(tried):
        item = by_id.get((source, str(ids[source])))
        if item is not None:
            return item, ("ok" if n == 0 else "healed"), item["ids"]

    if title:
        want = title.lower().strip()
        hits = [it for it in id_index["all"].get(kind, [])
                if it["title"].lower().strip() == want and (year is None or it.get("year") == year)]
        # Two library copies of the same movie share a TMDB number: still one item.
        identities = {it["ids"].get("tmdb") or it["ids"].get("tunarr") or id(it) for it in hits}
        if len(identities) == 1:
            best = _best_copy(hits)
            return best, "healed", best["ids"]
        if len(identities) > 1:
            return None, "ambiguous", None
    return None, "missing", None


# ── Title resolution ───────────────────────────────────────────────────────────

def _playable_count(programs):
    return sum(1 for p in programs if p.get("program", {}).get("state") != "missing")


def resolve_title(title, movie_map, show_map, kind=None):
    key = title.lower().strip()
    movie = movie_map.get(key) if kind != "show" else None
    show = show_map.get(key) if kind != "movie" else None
    # Same exact title for a movie AND a series (e.g. the 2017 "Baywatch" film vs the
    # 1989 series). A plain title can't disambiguate, so prefer whichever has more
    # PLAYABLE programs — the same tie-break build_library_index uses for dupes. A real
    # series (many episodes) beats a lone movie; an all-missing series yields to it.
    # A typed ref ({"movie": t} / {"show": t}, passed as `kind`) skips the tie-break.
    if movie and show:
        if _playable_count(show["programs"]) >= _playable_count([movie]):
            movie = None
        else:
            show = None
    if movie is not None:
        return {"type": "Movie", "title": title, "programs": [movie]}
    if show is not None:
        return {"type": "TV", "title": show["title"], "showId": show["showId"], "programs": show["programs"]}
    return None


# ── Franchise matching (live recipes) ──────────────────────────────────────────

def _word_boundary_match(value, title):
    """True if `value` appears in `title` on word boundaries (case-insensitive).

    Word-boundary, not raw substring: "It" matches "It Follows" but NOT
    "Little Women". Multi-word values work too ("Bad Boys" matches "Bad Boys II").
    """
    if not value:
        return False
    return re.search(r"\b" + re.escape(value) + r"\b", title, re.IGNORECASE) is not None


def match_titles(value, movie_map, show_map, order=None, exclude=None):
    """Franchise matcher for {"match": "title_contains"} content refs.

    Scans the Tunarr library for titles containing `value` on word boundaries and
    returns (resolved_items, preview). `resolved_items` are ready for build_schedule;
    `preview` is a [{title, year}] list (same order) for the author-time confirm UI.

    order="release_date" sorts movies by releaseDate ascending (unknown dates last);
    any other value sorts alphabetically. `exclude` is a case-insensitive list of
    titles to drop (the per-recipe false-positive escape hatch).
    """
    exclude_set = {e.lower().strip() for e in (exclude or [])}
    matched = []  # (sort_release_ms, year, title, item)

    for key, p in movie_map.items():
        if key in exclude_set:
            continue
        prog = p.get("program", {})
        title = prog.get("title", "")
        if _word_boundary_match(value, title):
            release_ms = prog.get("releaseDate")
            matched.append((
                release_ms if release_ms is not None else float("inf"),
                prog.get("year"),
                title,
                {"type": "Movie", "title": title, "programs": [p]},
            ))

    for key, s in show_map.items():
        if key in exclude_set:
            continue
        title = s["title"]
        if _word_boundary_match(value, title):
            first_prog = s["programs"][0].get("program", {}) if s.get("programs") else {}
            matched.append((
                float("inf"),  # shows have no single release date — sort to the end
                first_prog.get("year"),
                title,
                {"type": "TV", "title": title, "showId": s["showId"], "programs": s["programs"]},
            ))

    if order == "release_date":
        matched.sort(key=lambda t: (t[0], t[2].lower()))
    else:
        matched.sort(key=lambda t: t[2].lower())

    resolved = [t[3] for t in matched]
    preview = [{"title": t[2], "year": t[1]} for t in matched]
    return resolved, preview


def _norm_franchise_name(name):
    return " ".join((name or "").lower().split())


def load_franchise_index(data_dir):
    """Franchise membership from the Planner's caches, keyed by normalized name.

    {norm_name: {"name": display_name, "titles": [member title, ...]}}
    Sources: data_dir/wikidata_cache.json (series/franchise members, spans movies
    and TV) and data_dir/tmdb_enrichment.json (belongs_to_collection groups).
    TMDB wins name collisions (its collection data is more precise — same rule as
    the Planner's _merge_franchises). Best-effort: a missing/corrupt cache simply
    contributes nothing; worst case is {}.
    """
    index = {}

    try:
        with open(os.path.join(str(data_dir), "wikidata_cache.json"), encoding="utf-8") as f:
            for fr in (json.load(f).get("franchises") or []):
                name = (fr.get("name") or "").strip()
                titles = [m.get("title") for m in fr.get("members") or [] if m.get("title")]
                if name and titles:
                    index[_norm_franchise_name(name)] = {"name": name, "titles": titles}
    except (OSError, ValueError):
        pass

    try:
        with open(os.path.join(str(data_dir), "tmdb_enrichment.json"), encoding="utf-8") as f:
            enrichment = json.load(f).get("enrichment") or {}
        buckets = {}
        for title, rec in enrichment.items():
            coll = rec.get("collection") or {}
            coll_id, coll_name = coll.get("id"), (coll.get("name") or "").strip()
            if coll_id and coll_name:
                buckets.setdefault(coll_id, {"name": coll_name, "titles": []})["titles"].append(title)
        for b in buckets.values():
            index[_norm_franchise_name(b["name"])] = b  # TMDB overwrites → wins
    except (OSError, ValueError):
        pass

    return index


def match_franchise(name, franchise_index, movie_map, show_map, order=None, exclude=None):
    """Resolver for {"match": "franchise"} content refs.

    Identity-based: members come from the cached TMDB/Wikidata franchise data
    (load_franchise_index), NOT from name matching — so a franchise channel works
    even when members share no words with the franchise name (MCU → "Iron Man").
    Returns (resolved_items, preview) exactly like match_titles. Unknown
    franchise or missing index → ([], []) — callers treat that as "matched
    nothing" and refuse to wipe live channels downstream.
    """
    entry = (franchise_index or {}).get(_norm_franchise_name(name))
    if not entry:
        return [], []

    exclude_set = {e.lower().strip() for e in (exclude or [])}
    matched = []  # (sort_release_ms, year, title, item) — same shape as match_titles

    for member_title in entry["titles"]:
        key = (member_title or "").lower().strip()
        if not key or key in exclude_set:
            continue
        p = movie_map.get(key)
        if p is not None:
            prog = p.get("program", {})
            release_ms = prog.get("releaseDate")
            title = prog.get("title", member_title)
            matched.append((
                release_ms if release_ms is not None else float("inf"),
                prog.get("year"), title,
                {"type": "Movie", "title": title, "programs": [p]},
            ))
            continue
        s = show_map.get(key)
        if s is not None:
            first_prog = s["programs"][0].get("program", {}) if s.get("programs") else {}
            matched.append((
                float("inf"),  # shows have no single release date — sort to the end
                first_prog.get("year"), s["title"],
                {"type": "TV", "title": s["title"], "showId": s["showId"], "programs": s["programs"]},
            ))

    if order == "release_date":
        matched.sort(key=lambda t: (t[0], t[2].lower()))
    else:
        matched.sort(key=lambda t: t[2].lower())

    return [t[3] for t in matched], [{"title": t[2], "year": t[1]} for t in matched]


# ── Plex collection resolution ─────────────────────────────────────────────────

def get_plex_sections(plex_url, token):
    data = plex_get(plex_url, token, "/library/sections")
    if not data:
        return []
    return data["MediaContainer"].get("Directory", [])


_PLEX_KIND = {"movie": "movie", "show": "show"}


class _Resolved(dict):
    """An item resolve_content has already matched (a saved entry that carries ids),
    waiting in the ordered list so it keeps its place among the other entries."""


def resolve_collection_members(plex_url, token, name, sections, cache):
    """The members of a named Plex collection (cached), as dicts:
    {"title", "kind" ("movie" / "show" / None for anything else), "plex_id", "year"}.

    Plex already says what each member IS and gives its own id in this same answer —
    a title alone loses both, and then a movie and a same-named show can't be told apart.
    """
    key = name.lower().strip()
    if key in cache:
        return cache[key]

    members = []
    for section in sections:
        section_key = section.get("key")
        data = plex_get(plex_url, token, f"/library/sections/{section_key}/collections")
        if not data:
            continue
        collections = data["MediaContainer"].get("Metadata", [])
        match = next((c for c in collections if c.get("title", "").lower().strip() == key), None)
        if match:
            rating_key = match["ratingKey"]
            # Some Plex collection types (e.g. Kometa smart collections) return
            # size=0 from /library/metadata/{id}/children but work correctly via
            # /library/collections/{id}/children — try collections endpoint first.
            for children_path in (
                f"/library/collections/{rating_key}/children",
                f"/library/metadata/{rating_key}/children",
            ):
                items_data = plex_get(plex_url, token, children_path)
                if items_data:
                    items = items_data["MediaContainer"].get("Metadata", [])
                    members = [
                        {"title": item["title"],
                         "kind": _PLEX_KIND.get(item.get("type")),
                         "plex_id": str(item["ratingKey"]) if item.get("ratingKey") is not None else None,
                         "year": item.get("year")}
                        for item in items if item.get("title")
                    ]
                    if members:
                        break
            break

    cache[key] = members
    return members


def resolve_collection(plex_url, token, name, sections, cache):
    """Return a list of titles from a named Plex collection (cached)."""
    return [m["title"] for m in resolve_collection_members(plex_url, token, name, sections, cache)]


def _resolve_collection_member(member, movie_map, show_map, id_index):
    """Find the library item for one Plex collection member — by Plex's own id when we
    have the id index, never by a bare title that could also be a different thing.

    1. Plex's id (and whether it's a movie or a show) → the exact item.
    2. Tunarr hasn't caught up (Plex gave it a new id, or an older Tunarr sends no ids):
       the title + year, if that names exactly one item of that kind.
    3. The year can't settle it — Tunarr has no year for the item, or a different one
       (Plex and Tunarr often disagree by a year), or two items share title AND year:
       the title alone, restricted to that kind. That is exactly what v0.8.1 matched
       (bare title), so nothing it found goes missing; the kind still keeps a movie and
       a same-named show apart.
    A member with no year of its own whose title names several items of its kind is
    reported missing rather than guessed — Plex always sends the year, so that only
    happens for odd metadata.
    Without the id index (older callers) it still uses the movie/show label, which is
    enough to stop a movie and a same-named show being mixed up."""
    kind = member.get("kind")
    if id_index is None or kind is None:
        return resolve_title(member["title"], movie_map, show_map, kind=kind)
    if member.get("plex_id"):
        item = find_by_plex_id(kind, member["plex_id"], id_index)
        if item is not None:
            return item
    year = member.get("year")
    item, status, _ids = resolve_by_ids(kind, {}, member["title"], year, id_index)
    if item is not None:
        return item
    if year is None and status == "ambiguous":
        return None
    return resolve_title(member["title"], movie_map, show_map, kind=kind)


# ── Content resolution ─────────────────────────────────────────────────────────

def resolve_content(content_list, movie_map, show_map,
                    plex_url=None, plex_token=None, plex_sections=None, collection_cache=None,
                    franchise_index=None, id_index=None, report=None, server=None):
    """Resolve a channel's content list into (resolved_items, missing).

    `server` is the media server the channel plays from (channel_server); the maps and
    `id_index` must come from that server's index. It only matters for collection refs:
    collections are read from Plex, so on a Jellyfin channel they are skipped with a
    warning (and reported missing) rather than matched into Jellyfin items.

    Each entry is one of:
    - A plain title string — matched against the Tunarr library index by exact title.
    - A {"movie": "Title"} or {"show": "Title"} ref — exact title, restricted to that
      media type (disambiguates a movie and a show that share a title).
    - The same ref with saved numbers — {"movie": "Aladdin", "year": 2019, "ids":
      {"tmdb": .., "plex": .., "tunarr": ..}} — finds that exact item by its numbers
      through `id_index` (see resolve_by_ids), so two things sharing a title can't be
      mixed up. A stale number heals from a spare; if nothing fits it is reported as
      missing and never guessed. Without `id_index` the title and type are used.
    - A {"collection": "Name"} ref — expanded to its members via Plex. Each member is
      matched by Plex's own id (and movie/show label) through `id_index`, not by title,
      so a collection's "Wonder Woman" the movie can't turn into the show.
    - A {"match": "title_contains", "value": "..."} ref — word-boundary scan of the
      Tunarr library; order/exclude supported.
    - A {"match": "franchise", "name": "..."} ref — identity-based resolution via the
      franchise index (load_franchise_index). Requires franchise_index to be passed;
      a missing index or unknown franchise name degrades to a missing-entry warning so
      downstream refuse-to-wipe guards keep live channels safe.

    Returns (resolved_items, missing): resolved_items are ready for build_schedule;
    missing is a list of titles/ref labels that could not be found.

    Pass a dict as `report` to also learn WHY, so a screen can tell the person instead of
    the item vanishing silently. It is filled with:
      report["missing"] = [{"label": .., "why": ..}]   — what was skipped, and the reason
      report["ambiguous"] = [{"label", "kind", "current", "options"}]
    a plain title that names more than one movie/show, with each option's ready-to-save
    entry and which one plays now (needs `id_index`),
      report["healed"]  = [{"entry", "kind", "title", "year", "ids"}]
    a saved entry whose main id went stale but was found again through a spare id
    (`entry` is the entry as saved, `ids`/`year`/`title` are the item's current ones).
    An entry found only by title + year plays but is not listed here, so its ids are
    never rewritten from a title match (see apply_healed).
    """
    plex_sections = plex_sections or []
    collection_cache = collection_cache if collection_cache is not None else {}

    # Expand {"collection": "Name"} → member titles; {"match": ...} → resolved items
    expanded_titles = []
    matched_items = []
    missing = []

    def _miss(label, why):
        missing.append(label)
        if report is not None:
            report.setdefault("missing", []).append({"label": label, "why": why})

    flagged = set()

    def _flag_ambiguous(title, kind):
        """A plain title (or a typed one without numbers) that names more than one thing
        is played as ONE of them, chosen arbitrarily — so say so, and let the person pick."""
        if report is None or id_index is None:
            return
        key = (title.lower().strip(), kind)
        if key in flagged:
            return
        flagged.add(key)
        found = _find_ambiguity(title, kind, movie_map, show_map, id_index)
        if found:
            report.setdefault("ambiguous", []).append(found)

    for entry in content_list:
        if isinstance(entry, dict) and ("movie" in entry or "show" in entry):
            kind = "movie" if "movie" in entry else "show"
            if entry.get("ids") and id_index is not None:
                item, status, _ids = resolve_by_ids(kind, entry["ids"], entry[kind], entry.get("year"), id_index)
                if item is not None:
                    expanded_titles.append(_Resolved(item))  # keeps its place in the order
                    if status == "healed":
                        print(f"    Note: '{entry[kind]}' was found again through a backup number")
                        # Only an entry a spare id CONFIRMED is offered for write-back.
                        # A title + year match still plays, but its saved ids are never
                        # rewritten from it — refreshing ids must not rest on a guess.
                        if report is not None and _confirmed_by_id(entry["ids"], item):
                            report.setdefault("healed", []).append({
                                "entry": dict(entry), "kind": kind, "title": item["title"],
                                "year": item.get("year"), "ids": dict(item["ids"])})
                else:
                    why = "matches more than one item" if status == "ambiguous" else "was not found"
                    print(f"    WARNING: '{entry[kind]}' {why} (by its saved numbers, or by title + year)")
                    _miss(entry[kind], "matches more than one item — open the channel and pick which"
                          if status == "ambiguous" else "not found in your library")
            else:
                _flag_ambiguous(entry[kind], kind)
                expanded_titles.append((entry[kind], kind))  # resolved in order below
        elif isinstance(entry, dict) and "collection" in entry and server not in (None, "plex"):
            col_name = entry["collection"]
            print(f"    WARNING: Collection '{col_name}' skipped — collections on "
                  f"{SERVER_NAMES.get(server, server)} channels come in a later version")
            _miss(f"[collection:{col_name}]",
                  f"collections on {SERVER_NAMES.get(server, server)} channels come in a later version")
        elif isinstance(entry, dict) and "collection" in entry:
            col_name = entry["collection"]
            col_members = resolve_collection_members(plex_url, plex_token, col_name, plex_sections, collection_cache)
            if col_members:
                expanded_titles.extend(col_members)  # dicts: matched by Plex id below
                print(f"    Collection '{col_name}': {len(col_members)} titles")
            else:
                print(f"    WARNING: Collection '{col_name}' not found in Plex")
                _miss(f"[collection:{col_name}]", "collection not found in Plex")
        elif isinstance(entry, dict) and "match" in entry:
            if entry["match"] == "franchise" and entry.get("name"):
                fr_name = entry["name"]
                items, _ = match_franchise(fr_name, franchise_index, movie_map, show_map,
                                           order=entry.get("order"), exclude=entry.get("exclude"))
                if items:
                    matched_items.extend(items)
                    print(f"    Franchise '{fr_name}': {len(items)} titles")
                else:
                    print(f"    WARNING: franchise '{fr_name}' matched nothing (cache missing or no library members)")
                    _miss(f"[franchise:{fr_name}]", "franchise matched nothing in your library")
            elif entry["match"] == "title_contains" and entry.get("value"):
                value = entry["value"]
                items, _ = match_titles(value, movie_map, show_map,
                                        order=entry.get("order"), exclude=entry.get("exclude"))
                if items:
                    matched_items.extend(items)
                    print(f"    Match '{value}': {len(items)} titles")
                else:
                    print(f"    WARNING: match '{value}' matched nothing in library")
                    _miss(f"[match:{value}]", "matched nothing in your library")
            else:
                value = entry.get("value", "")
                print(f"    WARNING: unsupported match ref: {entry}")
                _miss(f"[match:{value or entry.get('match')}]", "unsupported reference")
        else:
            if isinstance(entry, str):
                _flag_ambiguous(entry, None)
            expanded_titles.append(entry)

    resolved = []
    for entry in expanded_titles:
        if isinstance(entry, _Resolved):
            resolved.append(dict(entry))
            continue
        if isinstance(entry, dict):  # a Plex collection member
            title = entry["title"]
            item = _resolve_collection_member(entry, movie_map, show_map, id_index)
        else:
            title, kind = entry if isinstance(entry, tuple) else (entry, None)
            item = resolve_title(title, movie_map, show_map, kind=kind)
        if item:
            resolved.append(item)
        else:
            _miss(title, "not found in your library")

    resolved.extend(matched_items)
    return resolved, missing


# ── Schedule builder ───────────────────────────────────────────────────────────

def _episode_sort_key(p):
    """Sort key for a show's episode programs in season/episode order.
    Uses real Tunarr field names: season={index: N} and episodeNumber.
    """
    prog = p.get("program", {})
    season_obj = prog.get("season") or {}
    season_num = season_obj.get("index") or 0 if isinstance(season_obj, dict) else 0
    return (season_num, prog.get("episodeNumber") or 0)


def _item_premiere_ms(item):
    """Premiere timestamp for timeline ordering: a movie's releaseDate; a show's
    earliest episode releaseDate (fallback: Jan 1 of its year). Unknown → +inf
    (sorts to the end, deterministically by title)."""
    progs = item.get("programs") or []
    dates = [p.get("program", {}).get("releaseDate") for p in progs]
    dates = [d for d in dates if d is not None]
    if dates:
        return min(dates)
    years = [p.get("program", {}).get("year") for p in progs]
    years = [y for y in years if y]
    if years:
        from datetime import datetime, timezone
        return datetime(min(years), 1, 1, tzinfo=timezone.utc).timestamp() * 1000
    return float("inf")


def movies_in_play_order(resolved_items):
    """The movie programs of a channel, each once, oldest first; unknown dates go last.

    A custom show plays "next" in its stored order, so this is what makes an ordered
    channel run chronologically.
    """
    movies = {p["id"]: p for item in resolved_items if item["type"] != "TV"
              for p in item["programs"]}

    def _key(p):
        prog = p.get("program", {})
        released = prog.get("releaseDate")
        return (released is None, 0 if released is None else released,
                (prog.get("title") or "").lower(), p["id"])
    return sorted(movies.values(), key=_key)


def build_schedule(shuffle_type, resolved_items, pad_ms=0, playback=None, custom_show_id=None):
    """Build a rolling random schedule.

    custom_show_id is the Tunarr custom show holding the channel's movies
    (movies_in_play_order), which the movies then play from. Without one they get a
    "movie" slot, which Tunarr 2026.10.4 and later reject (#49).

    pad_ms > 0 rounds each program up to the next pad_ms boundary, opening a flex
    gap after it (flexPreference="end"). That gap is what the channel's attached
    filler list ("commercials") fills at playback — see the Commercials feature.
    pad_ms == 0 (default) keeps episodes back-to-back, unchanged from before.

    playback is the optional per-channel structure dict:
    - {"structure": "interleaved", "episodes_per_block": N} reweights the random
      slots so movies play chronological at weight n_shows and show slots use "next"
      at weight N — on average N episodes air between consecutive movies.
    - {"structure": "timeline"} posts a Tunarr manual lineup in strict release order:
      items sorted by premiere (movie releaseDate; show's earliest episode date, year
      fallback, unknown → +inf); shows flattened in season/episode order at their
      premiere position. Commercials padding is a no-op in v1 (manual lineups
      don't auto-pad).
    - None (default) = unchanged legacy behavior (all weights 1).
    """
    all_programs = [p for item in resolved_items for p in item["programs"]]
    if not all_programs:
        return None

    if (playback or {}).get("structure") == "timeline":
        # Strict release order as ONE looping manual lineup: each item at its
        # premiere position; a show's full run plays there in season/episode order.
        # Manual lineups don't auto-pad, so commercials padding is ignored here (v1).
        lineup = []
        for item in sorted(resolved_items,
                           key=lambda it: (_item_premiere_ms(it),
                                           (it.get("title") or "").lower())):
            programs = item["programs"]
            if item["type"] == "TV":
                programs = sorted(programs, key=_episode_sort_key)
            for p in programs:
                lineup.append({"type": "content", "id": p["id"],
                               "duration": int(p.get("program", {}).get("duration") or 0) or 1})
        return {"type": "manual", "lineup": lineup, "append": False}

    is_ordered = shuffle_type == "ordered"
    is_block = shuffle_type == "block"

    slots = []
    seen_show_ids = set()
    has_movies = False

    for item in resolved_items:
        if item["type"] == "TV":
            show_id = item.get("showId")
            if show_id and show_id not in seen_show_ids:
                seen_show_ids.add(show_id)
                slots.append({
                    "type": "show",
                    "id": str(uuid.uuid4()),
                    "cooldownMs": 0,
                    "weight": 1,
                    "order": "next" if (is_ordered or is_block) else "shuffle",
                    "showId": show_id,
                })
        else:
            has_movies = True

    # A custom-show slot has no "chronological" order; its stored order is already that.
    by_date = "next" if custom_show_id else "chronological"
    movie_slot = None
    if has_movies:
        movie_slot = {
            "type": "movie",
            "id": str(uuid.uuid4()),
            "cooldownMs": 0,
            "weight": 1,
            "order": by_date if is_ordered else "shuffle",
        }
        if custom_show_id:
            movie_slot.update(type="custom-show", customShowId=custom_show_id)
        slots.append(movie_slot)

    structure = (playback or {}).get("structure")
    if structure == "interleaved":
        episodes_per_block = max(1, int((playback or {}).get("episodes_per_block") or 4))
        show_slots = [s for s in slots if s["type"] == "show"]
        for s in show_slots:
            s["order"] = "next"
            s["weight"] = episodes_per_block
        if movie_slot:
            movie_slot["order"] = by_date
            movie_slot["weight"] = max(1, len(show_slots))

    return {
        "type": "random",
        "programs": [p["id"] for p in all_programs],
        "schedule": {
            "type": "random",
            "flexPreference": "end",
            "maxDays": 30,
            "padMs": pad_ms,
            "padStyle": "episode",
            "randomDistribution": "uniform",
            "slots": slots,
        },
    }


def set_programming(tunarr_url, channel_id, schedule_payload, failure=None):
    return api(tunarr_url, "POST", f"/api/channels/{channel_id}/programming", body=schedule_payload,
               timeout=120, failure=failure)


# ── Custom shows (a channel's movies) ──────────────────────────────────────────
# Tunarr doesn't delete a custom show with its channel and gives it no description
# field, so the name is what marks one as ours and says which channel it belongs to.
# Only a name that parses here is ever deleted: a user's own custom shows, and the
# "<channel> Movies" ones Tunarr's upgrade makes, never are.

_CUSTOM_SHOW_NAME = re.compile(r".+ \[Programmarr ([0-9a-f]{12})\]", re.DOTALL)


def _channel_key(channel_id):
    """12 hex characters standing for a Tunarr channel id. A hash of the whole id, since
    Tunarr accepts any string as one and two could share a beginning or end."""
    return hashlib.sha256(channel_id.encode()).hexdigest()[:12]


def custom_show_name(channel_name, channel_id):
    return f"{channel_name or 'Channel'} [Programmarr {_channel_key(channel_id)}]"


def custom_show_channel_key(name):
    """The channel key in a custom show name Programmarr made, or None for any other name."""
    m = _CUSTOM_SHOW_NAME.fullmatch(name or "")
    return m.group(1) if m else None


def _owned_custom_shows(tunarr_url):
    """[(custom show id, channel key)] for Programmarr's own; empty if the list failed."""
    shows = api(tunarr_url, "GET", "/api/custom-shows")
    if not isinstance(shows, list):
        return []
    owned = [(s.get("id"), custom_show_channel_key(s.get("name")))
             for s in shows if isinstance(s, dict)]
    return [(show_id, key) for show_id, key in owned if show_id and key]


def _create_custom_show(tunarr_url, name, movies, failure):
    created = api(tunarr_url, "POST", "/api/custom-shows", body={
        "name": name,
        "programs": [{"type": "content", "id": p["id"],
                      "duration": int(p.get("program", {}).get("duration") or 0) or 1}
                     for p in movies],
        "syncMediaSourceId": None,
        "syncMediaSourceType": None,
        "syncExternalPlaylistId": None,
    }, timeout=120, failure=failure)
    return created.get("id") if isinstance(created, dict) else None


def delete_from_tunarr(tunarr_url, path):
    """Delete a channel or custom show. True once it's gone (already gone counts)."""
    failure = {}
    if api(tunarr_url, "DELETE", path, failure=failure) is not None or failure["status"] == 404:
        return True
    print(failure["message"])
    return False


def _delete_custom_show(tunarr_url, show_id):
    return delete_from_tunarr(tunarr_url, f"/api/custom-shows/{show_id}")


def _delete_channel_custom_shows(tunarr_url, channel_id, keep=None):
    for show_id, key in _owned_custom_shows(tunarr_url):
        if key == _channel_key(channel_id) and show_id != keep:
            _delete_custom_show(tunarr_url, show_id)


def remove_failed_channel(tunarr_url, channel_id):
    """Take back a channel this run made but couldn't fill, and its custom show. True once
    the channel is gone; while it isn't, it may be playing from the custom show."""
    if not delete_from_tunarr(tunarr_url, f"/api/channels/{channel_id}"):
        return False
    _delete_channel_custom_shows(tunarr_url, channel_id)
    return True


def definitely_refused(failure):
    """True if a failed call (see api()) certainly changed nothing: a 4xx other than 408.
    After a 5xx (a proxy giving up, Tunarr failing late) or no answer it may have."""
    status = failure.get("status") or 0
    return 400 <= status < 500 and status != 408


def find_empty_channel(tunarr_url, number, name):
    """The channel with this number, if it also has this name and nothing on it; else None.

    For a create call whose answer got lost: Tunarr picks the id, so this is the only way
    to find the channel it may have made. One with any programming isn't it.
    """
    channels = api(tunarr_url, "GET", "/api/channels")
    for ch in channels if isinstance(channels, list) else []:
        if ch.get("number") == number and same_channel_name(ch.get("name"), name):
            pr = api(tunarr_url, "GET", f"/api/channels/{ch['id']}/programming")
            if isinstance(pr, dict) and pr.get("lineup") == [] and not pr.get("programs"):
                return ch
    return None


def same_channel_name(a, b):
    return (a or "").strip().lower() == (b or "").strip().lower()


def program_channel(tunarr_url, channel_id, channel_name, shuffle, resolved, pad_ms=0,
                    playback=None, new_channel=False, failure=None):
    """Give a channel its programming. Every deploy and update goes through here.

    Movies go into a NEW custom show that the schedule then points at; the channel's
    previous one is deleted only after Tunarr took the new schedule, so a failure leaves
    the channel playing what it did. A Tunarr that won't make the custom show gets the
    old movie slot instead (up to 1.3.2 it can't take our request, but it still has that
    slot) — tried every time, so nothing has to be remembered or reset after an upgrade.

    new_channel skips looking for previous custom shows. Returns None if Tunarr didn't
    take the programming (`failure`, if given, then gets the "message", as in api());
    raises ChannelEngineError if there is nothing to schedule.
    """
    failure = {} if failure is None else failure
    is_timeline = (playback or {}).get("structure") == "timeline"
    movies = [] if is_timeline else movies_in_play_order(resolved)
    show_id, refused = None, {}
    if movies:
        show_id = _create_custom_show(
            tunarr_url, custom_show_name(channel_name, channel_id), movies, refused)

    schedule = build_schedule(SHUFFLE_MAP.get(shuffle, "shuffle"), resolved, pad_ms=pad_ms,
                              playback=playback, custom_show_id=show_id)
    if not schedule:
        raise ChannelEngineError("no schedule could be built (no content resolved)")

    result = set_programming(tunarr_url, channel_id, schedule, failure=failure)
    if result is None:
        # A refused custom show only matters, and is only shown, if the movie slot failed too.
        for f in (refused, failure):
            if f:
                print(f["message"])
        # If Tunarr may have taken the schedule after all, keep the custom show it points at.
        # The channel's next update clears whichever is left over.
        if show_id and definitely_refused(failure):
            _delete_custom_show(tunarr_url, show_id)
        failure.update(refused)   # the refused custom show is the real reason
        return None

    if not new_channel:
        _delete_channel_custom_shows(tunarr_url, channel_id, keep=show_id)
    return result


def sweep_custom_shows(tunarr_url):
    """Delete Programmarr's custom shows whose channel is gone; returns how many.

    Run after a deploy that deleted channels. Deletes nothing unless Tunarr gave a
    proper channel list: a failed request must not look like "no channels".
    """
    owned = _owned_custom_shows(tunarr_url)
    if not owned:
        return 0
    channels = api(tunarr_url, "GET", "/api/channels")
    if not isinstance(channels, list) or not all(
            isinstance(c, dict) and isinstance(c.get("id"), str) for c in channels):
        return 0
    alive = {_channel_key(c["id"]) for c in channels}
    return sum(_delete_custom_show(tunarr_url, show_id)
               for show_id, key in owned if key not in alive)


# ── Surgical diff deploy (Add/Edit mode) ───────────────────────────────────────

def classify_channels(
    desired: list[dict],
    deployed: list[dict],
    prior_managed: set[str] | None = None,
) -> dict:
    """Classify channels for a surgical diff deploy (Add/Edit mode).

    Pure function — no Tunarr or file I/O; fully unit-testable.

    Parameters
    ----------
    desired       : list of channel dicts from channels.draft.json (the planner's output).
    deployed      : list of channel dicts from channels.json (the currently-deployed managed set).
    prior_managed : set of lowercased channel names the planner built/deployed last time
                    (from ``planner_state.json["managed_names"]``).  When ``None`` or empty,
                    defaults to an empty set — no channels are deleted (safe, conservative
                    bootstrapping behaviour for installs that have no planner history yet).

    Returns a dict with five keys:
        create    — channels in desired but NOT in deployed (by name, case-insensitive).
        delete    — channels in deployed, absent from desired, AND whose name is in
                    ``prior_managed`` (i.e. the planner previously owned them and the user
                    intentionally removed them).
        update    — channels in both desired and deployed whose content, shuffle, or live
                    flag differs.  A ``live`` channel whose content changed always lands here
                    (update-in-place) — its Tunarr id is preserved.
        unchanged — channels present in both sets where nothing changed.
        foreign   — channels in deployed, absent from desired, whose name is NOT in
                    ``prior_managed``.  These are hand-authored channels (created outside
                    the planner) and are NEVER touched — not deleted, not created, not
                    updated.

    Identity = channel name (case-insensitive, stripped).  Names are deterministic
    in the Planner, so they are a stable key.

    Invariant enforcement (HARD — never relaxed):
    1. The ``delete`` bucket only ever contains planner-managed channels (prior_managed).
       Hand-authored / foreign channels land in ``foreign`` and are never auto-deleted.
    2. A ``live`` channel in the ``update`` bucket is always patched in place (never
       delete-and-recreated) — the caller's update loop preserves the Tunarr id and
       Plex DVR mapping.  A planner-managed live channel that the user explicitly removes
       (absent from desired, name in prior_managed) IS eligible for deletion — removing a
       channel from the planner is an intentional act and does not violate invariant 2
       (delete-RECREATE is what's forbidden; a plain delete is fine).
    3. Orphan channels (those in Tunarr but absent from channels.json) are not part of
       either input list and therefore cannot appear in any output bucket.
    """
    if prior_managed is None:
        prior_managed = set()

    def _key(ch):
        return (ch.get("name") or "").strip().lower()

    def _content_sig(ch):
        """Canonical content + shuffle + playback signature for change-detection."""
        return (
            json.dumps(ch.get("content", []), sort_keys=True),
            ch.get("shuffle", ""),
            bool(ch.get("live")),
            json.dumps(ch.get("playback") or {}, sort_keys=True),
        )

    desired_by_name: dict[str, dict] = {}
    for ch in desired:
        k = _key(ch)
        if k:
            desired_by_name[k] = ch

    deployed_by_name: dict[str, dict] = {}
    for ch in deployed:
        k = _key(ch)
        if k:
            deployed_by_name[k] = ch

    result: dict[str, list] = {"create": [], "delete": [], "update": [], "unchanged": [], "foreign": []}

    # desired channels: new or changed vs deployed
    for name, d_ch in desired_by_name.items():
        if name not in deployed_by_name:
            result["create"].append(d_ch)
        else:
            dep_ch = deployed_by_name[name]
            if _content_sig(d_ch) != _content_sig(dep_ch):
                result["update"].append({"desired": d_ch, "deployed": dep_ch})
            else:
                result["unchanged"].append(d_ch)

    # deployed channels not in desired: delete only if planner-managed; otherwise foreign
    for name, dep_ch in deployed_by_name.items():
        if name not in desired_by_name:
            if name in prior_managed:
                # Planner previously owned this channel and the user removed it — delete it.
                result["delete"].append(dep_ch)
            else:
                # Hand-authored or foreign — never auto-delete.
                result["foreign"].append(dep_ch)

    return result


def merge_deployed_numbers(desired: list[dict], deployed: list[dict]) -> list[dict]:
    """Return ``desired`` with each EXISTING channel's number set to its deployed number.

    Match is by name (case-insensitive, stripped).  A channel present in ``deployed``
    keeps the deployed number; a channel absent from ``deployed`` (a genuinely new
    channel) keeps its own number.

    Why: in Add/Edit mode ``compose`` renumbers the whole selection from ``highest+1``,
    so an already-deployed channel carries a throwaway high number in the draft.  The
    surgical deploy updates it IN PLACE (preserving the real Tunarr channel), so the
    written record must mirror the deployed number, not the draft number — otherwise
    channels.json desyncs from Tunarr.  New channels keep their draft number (which is
    above the existing set, so it can't collide).
    """
    dep_by_name = {(c.get("name") or "").strip().lower(): c.get("number") for c in deployed}
    out: list[dict] = []
    for ch in desired:
        dep_num = dep_by_name.get((ch.get("name") or "").strip().lower())
        out.append({**ch, "number": dep_num} if dep_num is not None else ch)
    return out


# ── In-place channel updates (live recipes) ────────────────────────────────────

def find_channel_by_number(tunarr_url, number):
    """Return the live Tunarr channel dict (incl. id) for a channel number, or None."""
    for ch in api(tunarr_url, "GET", "/api/channels") or []:
        if ch.get("number") == number:
            return ch
    return None


def _custom_show_program_ids(tunarr_url, show_id):
    """The ids of every program in a custom show, or None if they can't be read. Empty when
    the show is gone: Tunarr answers that with an empty list (its API also allows a 404)."""
    failure = {}
    programs = api(tunarr_url, "GET", f"/api/custom-shows/{show_id}/programs", failure=failure)
    if failure.get("status") == 404:
        return set()
    if failure:
        print(failure["message"])
    if not isinstance(programs, list) or not all(
            isinstance(p, dict) and isinstance(p.get("id"), str) for p in programs):
        return None
    return {p["id"] for p in programs}


def read_channel_programming(tunarr_url, channel_id):
    """Return the set of program IDs currently scheduled on a channel, or None on error.

    Uses GET /api/channels/{id}/programming. The `programs` field is a dict keyed by
    program ID (the same id-space as build_library_index's p["id"]), so its keys are
    the current content set. Falls back to distinct content lineup ids if absent.
    This set is the "current" side of the scheduler's change-detection diff.

    That only covers what airs in the ~30 days Tunarr lays out. Movies played from a
    custom show (whoever made it) can be more than fit, so all it holds is added. If the
    custom show is gone or empty the set is empty, so the channel counts as changed and
    the update rebuilds it. We schedule one custom show per channel, so only one is read.
    """
    pr = api(tunarr_url, "GET", f"/api/channels/{channel_id}/programming")
    if not pr:
        return None
    programs = pr.get("programs")
    if isinstance(programs, dict):
        current = set(programs.keys())
    else:
        current = {i["id"] for i in pr.get("lineup", []) if i.get("type") == "content" and i.get("id")}
    show_id = next((s.get("customShowId") for s in (pr.get("schedule") or {}).get("slots") or []
                    if s.get("type") == "custom-show"), None)
    if not show_id:
        return current
    contents = _custom_show_program_ids(tunarr_url, show_id)
    return current | contents if contents else contents


def update_channel_in_place(tunarr_url, number, shuffle, resolved, pad_ms=0, expected_name=None, playback=None):
    """Patch an existing channel's programming in place — never delete/recreate.

    Looks the channel up by number (preserving its Tunarr id and Plex DVR mapping),
    rebuilds the schedule from `resolved`, and POSTs it. This is the primitive the
    live-channel scheduler calls after detecting a content change. Raises
    ChannelEngineError if the channel is missing, no schedule can be built, or Tunarr
    doesn't accept it.

    pad_ms preserves a commercials channel's gap on live updates (the attached filler
    list survives — only programming is replaced — but the pad must be re-applied or the
    gap, and thus the commercials, would vanish after a cycle). Similarly, playback
    (the per-channel structure dict) must be re-applied on live updates for the same
    reason as pad_ms — omitting it would silently revert an interleaved or timeline
    channel to the default shuffle behavior after each cycle.

    expected_name guards against the by-number scramble: if given, the Tunarr channel
    found at `number` must carry that name (case/space-insensitive) or we refuse to
    patch. channels.json can drift out of sync with Tunarr's numbering (two Programmarr
    instances writing one Tunarr; an orphan channel shifting numbers), in which case
    blind by-number patching overwrites the wrong channel. Mismatch ⇒ skip, never scramble.
    """
    ch = find_channel_by_number(tunarr_url, number)
    if not ch:
        raise ChannelEngineError(f"Channel #{number} not found in Tunarr")
    if expected_name is not None and not same_channel_name(ch.get("name"), expected_name):
        raise ChannelEngineError(
            f"Channel #{number} name mismatch: Tunarr has '{ch.get('name')}', "
            f"expected '{expected_name}' — refusing to overwrite "
            f"(channels.json out of sync with Tunarr)")
    failure = {}
    try:
        result = program_channel(tunarr_url, ch["id"], ch.get("name"), shuffle, resolved,
                                 pad_ms=pad_ms, playback=playback, failure=failure)
    except ChannelEngineError as e:
        raise ChannelEngineError(f"Channel #{number}: {e}") from e
    if result is None:
        reason = failure.get("message", "").strip(" !")
        raise ChannelEngineError(f"Channel #{number}: Tunarr did not accept the programming"
                                 + (f" ({reason})" if reason else ""))
    return result
