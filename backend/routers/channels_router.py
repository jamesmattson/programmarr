import asyncio
import json
import os
import sys
from pathlib import Path

from fastapi import APIRouter, HTTPException

# backend/ is on sys.path when running under uvicorn/the app; add it for direct
# imports (tests, type checkers) so channel_engine and scheduler resolve correctly.
_BACKEND = Path(__file__).resolve().parent.parent
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

import channel_engine  # noqa: E402
import library_cache   # noqa: E402
import scheduler       # noqa: E402  (shared deploy_lock)
import badge_renderer  # noqa: E402
import icon_engine     # noqa: E402

router = APIRouter()
DATA_DIR = Path(os.environ.get("PROGRAMMARR_DATA", Path(__file__).parent.parent.parent))


def _path() -> Path:
    return DATA_DIR / "channels.json"


def _load_config() -> dict:
    try:
        with open(DATA_DIR / "config.json") as f:
            return json.load(f)
    except Exception:
        return {}


def load() -> dict:
    try:
        with open(_path()) as f:
            data = json.load(f)
        if isinstance(data, list):
            return {"channels": data, "orphaned": [], "suggested_channels": []}
        return data
    except FileNotFoundError:
        return {"channels": [], "orphaned": [], "suggested_channels": []}
    except Exception as e:
        raise HTTPException(500, f"channels.json unreadable: {e}")


def save(data: dict):
    with open(_path(), "w") as f:
        json.dump(data, f, indent=2)


@router.get("/channels")
def get_channels():
    return load()


def _server_tag_or_400(channel: dict):
    """A channel's `server` as it should be stored: "jellyfin", or None (no key — Plex).
    "plex" is accepted and stored as no key; any other value is a 400."""
    try:
        return channel_engine.channel_server_tag(channel.get("server"))
    except ValueError as e:
        raise HTTPException(400, str(e))


def _set_server_tag(channel: dict, tag) -> None:
    if tag:
        channel["server"] = tag
    else:
        channel.pop("server", None)


@router.put("/channels")
def replace_channels(data: dict):
    # Each channel keeps the server tag it was sent with; only a known one is stored.
    for ch in data.get("channels") or []:
        if isinstance(ch, dict) and "server" in ch:
            _set_server_tag(ch, _server_tag_or_400(ch))
    save(data)
    return {"ok": True}


@router.get("/channels/{number}")
def get_channel(number: int):
    for ch in load().get("channels", []):
        if ch.get("number") == number:
            return ch
    raise HTTPException(404, f"Channel {number} not found")


@router.put("/channels/{number}")
def update_channel(number: int, channel: dict):
    data = load()
    for i, ch in enumerate(data.get("channels", [])):
        if ch.get("number") == number:
            # The icon pin is owned by POST /channels/{n}/icon; the editor's
            # payload never carries it, so keep the saved one (#48).
            channel.pop("icon", None)
            if "icon" in ch:
                channel["icon"] = ch["icon"]
            # Which server a channel plays from is fixed when it's built: the editor's
            # payload doesn't carry it, so keep the saved one — a save never drops a
            # Jellyfin tag nor adds one to a Plex channel. A payload naming the other
            # server is refused rather than silently ignored.
            sent = _server_tag_or_400(channel)
            saved = "jellyfin" if ch.get("server") == "jellyfin" else None
            if "server" in channel and sent != saved:
                raise HTTPException(400, "A channel's media server can't be changed by "
                                         "editing it — build it again for the other server.")
            channel.pop("server", None)
            if "server" in ch:
                channel["server"] = ch["server"]   # exactly as saved
            data["channels"][i] = channel
            save(data)
            return {"ok": True}
    raise HTTPException(404, f"Channel {number} not found")


@router.delete("/channels/{number}")
def delete_channel(number: int):
    data = load()
    before = len(data.get("channels", []))
    data["channels"] = [ch for ch in data.get("channels", []) if ch.get("number") != number]
    if len(data["channels"]) == before:
        raise HTTPException(404, f"Channel {number} not found")
    save(data)
    return {"ok": True}


@router.post("/channels/{number}/apply")
async def apply_channel(number: int):
    """Push ONE channel to Tunarr in place (preserves Tunarr id / Plex mapping).
    Edit-only: the channel must already exist in Tunarr — new channels go through
    the Planner deploy flow."""
    ch = next((c for c in load().get("channels", []) if c.get("number") == number), None)
    if ch is None:
        raise HTTPException(404, f"Channel {number} not in channels.json")

    cfg = _load_config()
    tunarr_url = cfg.get("tunarr_url", "").rstrip("/")
    channel_engine.set_tunarr_auth_from_config(cfg)
    plex_url = cfg.get("plex_url", "").rstrip("/")
    plex_token = cfg.get("plex_token", "")
    if not tunarr_url:
        raise HTTPException(400, "Tunarr not configured")

    reached_tunarr = {"patched": False}  # set once Tunarr's channel has been patched

    server = channel_engine.channel_server(ch)   # no `server` key = Plex, as always

    def _do():
        # Only this channel's server's copies — never another server's.
        library_index = channel_engine.build_index_for_server(tunarr_url, server, cfg)
        movie_map, show_map = library_index
        report = {}

        plex_sections, collection_cache = [], {}
        if server == "plex" and any(isinstance(it, dict) and "collection" in it
                                    for it in ch.get("content", [])):
            if plex_url and plex_token:
                plex_sections = channel_engine.get_plex_sections(plex_url, plex_token)

        resolved, _missing = channel_engine.resolve_content(
            ch.get("content", []), movie_map, show_map,
            plex_url=plex_url, plex_token=plex_token,
            plex_sections=plex_sections, collection_cache=collection_cache,
            franchise_index=channel_engine.load_franchise_index(DATA_DIR),
            id_index=channel_engine.library_id_index(library_index), report=report,
            server=server,
        )
        if not resolved:
            raise channel_engine.ChannelEngineError(
                "resolved to empty — refusing to wipe the channel")

        if channel_engine.find_channel_by_number(tunarr_url, number) is None:
            raise channel_engine.ChannelEngineError(
                f"Channel #{number} not in Tunarr — create it in the Planner first")

        comm = ch.get("commercials") or {}
        pad_ms = int(comm.get("pad_minutes", 5)) * 60000 if comm.get("filler_list_id") else 0
        channel_engine.update_channel_in_place(
            tunarr_url, number, ch.get("shuffle", "shuffle"), resolved, pad_ms=pad_ms,
            expected_name=ch.get("name"), playback=ch.get("playback"))
        reached_tunarr["patched"] = True

        # An entry whose first id went stale but that a spare id confirmed gets the item's
        # current ids written back, so the next resolve matches on the first id. Re-loaded
        # fresh, and only that channel's content is touched. (Entries found only by title +
        # year are never reported as healed, so they are never rewritten.)
        if report.get("healed"):
            data = load()
            for saved in data.get("channels", []):
                if saved.get("number") == number:
                    refreshed = channel_engine.apply_healed(saved.get("content", []), report["healed"])
                    if refreshed != saved.get("content"):
                        saved["content"] = refreshed
                        save(data)
                    break
        return len(resolved)

    try:
        async with scheduler.deploy_lock:
            count = await asyncio.to_thread(_do)
        return {"ok": True, "number": number, "program_count": count}
    except channel_engine.ChannelEngineError as e:
        raise HTTPException(409, str(e))
    finally:
        # Once Tunarr was patched the library view is out of date — clear it even if a
        # later step (writing healed ids back) failed. Refused before Tunarr: keep it.
        if reached_tunarr["patched"]:
            library_cache.invalidate()


@router.post("/channels/{number}/icon")
async def channel_icon(number: int, body: dict):
    """Set or pin a channel's Tunarr icon.

    body: {"mode": "badge" | "tmdb" | "custom" | "clear", "url": "..."(custom only)}
    badge/tmdb/custom write a pin into channels.json ("icon": {..., "pinned": true})
    so automatic art passes (fetch_images.py) skip the channel; "clear" resets the
    Tunarr icon to default and removes the pin (back to automatic).
    """
    mode = (body or {}).get("mode")
    if mode not in ("badge", "tmdb", "custom", "clear"):
        raise HTTPException(422, "mode must be one of: badge, tmdb, custom, clear")

    data = load()
    ch = next((c for c in data.get("channels", []) if c.get("number") == number), None)
    if ch is None:
        raise HTTPException(404, f"Channel {number} not in channels.json")

    cfg = _load_config()
    tunarr_url = cfg.get("tunarr_url", "").rstrip("/")
    channel_engine.set_tunarr_auth_from_config(cfg)
    if not tunarr_url:
        raise HTTPException(400, "Tunarr not configured")

    name = (ch.get("name") or "").strip()

    def _do():
        summary = channel_engine.find_channel_by_number(tunarr_url, number)
        if summary is None:
            raise channel_engine.ChannelEngineError(
                f"Channel #{number} not in Tunarr — deploy it first")
        tch = icon_engine.get_full_channel(tunarr_url, summary["id"])
        if tch is None:
            raise channel_engine.ChannelEngineError("Could not read channel from Tunarr")

        if mode == "clear":
            if not icon_engine.clear_tunarr_channel_icon(tunarr_url, tch):
                raise channel_engine.ChannelEngineError("Tunarr icon reset failed")
            return ""

        if mode == "custom":
            url = (body.get("url") or "").strip()
            if not url:
                raise channel_engine.ChannelEngineError("url required for custom mode")
        elif mode == "badge":
            spec = icon_engine.load_spec_hints(
                DATA_DIR / "planner_state.json").get(name.lower(), {})
            png = badge_renderer.render_badge(
                name, kind=spec.get("kind"), genre=icon_engine.spec_genre(spec))
            url = icon_engine.upload_image_to_tunarr(
                tunarr_url, png, f"programmarr-ch{number}-{os.urandom(4).hex()}.png")
        else:  # tmdb
            key = cfg.get("tmdb_api_key", "")
            if not key:
                raise channel_engine.ChannelEngineError(
                    "tmdb_api_key not configured — use a badge or custom URL")
            spec = icon_engine.load_spec_hints(
                DATA_DIR / "planner_state.json").get(name.lower(), {})
            url = icon_engine.resolve_tmdb_logo(
                icon_engine.icon_attempts(ch, spec.get("kind")), key)
            if not url:
                raise channel_engine.ChannelEngineError(
                    "No verified TMDB logo for this channel — use a badge or custom URL")

        if not icon_engine.set_tunarr_channel_icon(tunarr_url, tch, url):
            raise channel_engine.ChannelEngineError("Tunarr icon update failed")
        return url

    try:
        async with scheduler.deploy_lock:
            url = await asyncio.to_thread(_do)
    except channel_engine.ChannelEngineError as e:
        raise HTTPException(409, str(e))

    if mode == "clear":
        ch.pop("icon", None)
    else:
        ch["icon"] = {"mode": mode, "url": url, "pinned": True}
    save(data)
    return {"ok": True, "mode": mode, "url": url}


def _tunarr_url_or_400(cfg):
    tunarr_url = cfg.get("tunarr_url", "").rstrip("/")
    if not tunarr_url:
        raise HTTPException(400, "Tunarr not configured")
    channel_engine.set_tunarr_auth_from_config(cfg)
    return tunarr_url


def _lookup_server_or_400(server: str):
    """The `server` query value as a library_cache server: None (Plex — also for "" and
    "plex") or "jellyfin". Anything else is a 400."""
    try:
        return channel_engine.channel_server_tag(server or None)
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.get("/library/lookup")
async def library_lookup(title: str, kind: str = "", refresh: bool = False, server: str = ""):
    """Every movie/show in the library with exactly this title, each with a ready-to-save
    channel entry that carries its own ids ({"movie": .., "year": .., "ids": {..}}).
    One match: the Add box pins it. Several: it asks. None: it adds the text as typed.
    `server` is the open channel's server ("jellyfin"); none given means Plex, as before —
    only that server's items are offered."""
    if kind not in ("", "movie", "show"):
        raise HTTPException(400, "kind must be 'movie' or 'show'")
    server = _lookup_server_or_400(server)
    cfg = _load_config()
    if server is not None:
        # A server that isn't set up: the same 400 as the pipeline routes, before any
        # Tunarr read. (Plex requests are unchanged.)
        try:
            channel_engine.run_server(cfg, server)
        except channel_engine.ChannelEngineError as e:
            raise HTTPException(400, str(e))
    tunarr_url = _tunarr_url_or_400(cfg)
    try:
        if server is None:
            library_index = await asyncio.to_thread(library_cache.get, tunarr_url, refresh)
        else:
            library_index = await asyncio.to_thread(library_cache.get, tunarr_url, refresh, server)
    except channel_engine.ChannelEngineError as e:
        raise HTTPException(502, str(e))
    id_index = channel_engine.library_id_index(library_index)
    if id_index is None:
        return {"matches": []}
    matches = []
    for item in channel_engine.find_by_title(title, id_index, kind or None):
        k = "movie" if item["type"] == "Movie" else "show"
        matches.append({"kind": k, "title": item["title"], "year": item.get("year"),
                        "entry": channel_engine.entry_for_item(item)})
    return {"matches": matches}


@router.get("/channels/{number}/review")
async def channel_review(number: int, refresh: bool = False):
    """Check ONE channel against the library right now, without deploying anything: what
    it would skip (and why), what it would find again through a spare id, and every plain
    title that names more than one movie/show, with the choices. Nothing is written, and
    Tunarr's channels are never touched; the editor shows this when it opens."""
    ch = next((c for c in load().get("channels", []) if c.get("number") == number), None)
    if ch is None:
        raise HTTPException(404, f"Channel {number} not in channels.json")
    cfg = _load_config()
    tunarr_url = _tunarr_url_or_400(cfg)
    plex_url, plex_token = cfg.get("plex_url", "").rstrip("/"), cfg.get("plex_token", "")
    server = channel_engine.channel_server(ch)   # no `server` key = Plex, as always

    def _check():
        # This channel's server's cached index — another server's is never used.
        library_index = (library_cache.get(tunarr_url, refresh) if server == "plex"
                         else library_cache.get(tunarr_url, refresh, server))
        movie_map, show_map = library_index
        content = ch.get("content", [])
        plex_sections = []
        if server == "plex" and plex_url and plex_token and any(
                isinstance(it, dict) and "collection" in it for it in content):
            plex_sections = channel_engine.get_plex_sections(plex_url, plex_token)
        report = {}
        channel_engine.resolve_content(
            content, movie_map, show_map, plex_url=plex_url, plex_token=plex_token,
            plex_sections=plex_sections, collection_cache={},
            franchise_index=channel_engine.load_franchise_index(DATA_DIR),
            id_index=channel_engine.library_id_index(library_index), report=report,
            server=server)
        return channel_engine.summarize_report(report)

    try:
        return await asyncio.to_thread(_check)
    except channel_engine.ChannelEngineError as e:
        raise HTTPException(502, str(e))


@router.get("/library/titles")
def library_titles():
    csv = DATA_DIR / "plex_library.csv"
    if not csv.exists():
        return []
    titles = []
    try:
        with open(csv, encoding="utf-8") as f:
            for i, line in enumerate(f):
                if i == 0:
                    continue
                parts = line.split(",", 1)
                if parts:
                    titles.append(parts[0].strip().strip('"'))
    except Exception:
        pass
    return titles
