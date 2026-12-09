"""test_startup_no_rewrite.py — starting the app never rewrites a Plex user's files (#36).

A channel with no "server" key is a Plex channel, always: nothing tags existing channels
"plex", and nothing rewrites channels.json or the Planner draft when the app starts. This
runs the real FastAPI lifespan (backend/main.py — which also starts the live-channel
scheduler) over a data dir with untagged channels and checks both files are
byte-for-byte what they were, with only Plex set up and with Plex + Jellyfin set up.
"""

import asyncio
import json
import urllib.request

import pytest

import main
import scheduler
from routers import channels_router, config_router, pipeline_router, recipes_router, status_router

PLEX_CFG = {"tunarr_url": "http://tunarr.test:8000", "plex_url": "http://plex.test:32400",
            "plex_token": "tok", "recipes_enabled": True, "recipe_interval_hours": 1}
BOTH_CFG = {**PLEX_CFG, "jellyfin_url": "http://jf.test:8096", "jellyfin_api_key": "key"}

CHANNELS = {"channels": [
    {"number": 1, "name": "Cheers 24/7", "shuffle": "ordered", "content": ["Cheers"]},
    {"number": 2, "name": "Live Heat", "shuffle": "shuffle", "live": True,
     "content": [{"match": "title_contains", "value": "Heat", "order": "release_date",
                  "exclude": []}]},
], "orphaned": [], "suggested_channels": []}
DRAFT = {"channels": [
    {"number": 3, "name": "Comedy Movies", "shuffle": "shuffle", "content": ["Airplane!"]},
], "orphaned": [], "suggested_channels": []}


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    for mod in (main, scheduler, channels_router, config_router, pipeline_router,
                recipes_router, status_router):
        if hasattr(mod, "DATA_DIR"):
            monkeypatch.setattr(mod, "DATA_DIR", tmp_path)
    monkeypatch.setattr(scheduler, "LOGS_DIR", tmp_path / "logs")
    monkeypatch.setattr(scheduler, "_state", {"paused": False, "running": False,
                                              "last_cycle": None, "last_auto_run": None})

    def no_network(*a, **k):
        raise OSError("no network in tests")
    monkeypatch.setattr(urllib.request, "urlopen", no_network)
    return tmp_path


def _start_and_stop():
    async def run():
        async with main.lifespan(main.app):
            # Let the scheduler loop run its first pass (recipes_enabled is on, so it
            # attempts a cycle; Tunarr is unreachable, which it must survive).
            await asyncio.sleep(0.5)
    asyncio.run(run())


@pytest.mark.parametrize("cfg", [PLEX_CFG, BOTH_CFG], ids=["plex_only", "plex_and_jellyfin"])
def test_startup_leaves_untagged_channels_byte_identical(data_dir, cfg):
    (data_dir / "config.json").write_text(json.dumps(cfg, indent=4), encoding="utf-8")
    # Hand-written spacing (not what json.dump would produce) so any rewrite shows.
    channels_raw = json.dumps(CHANNELS, indent=3).replace("\n", "\r\n").encode("utf-8")
    draft_raw = json.dumps(DRAFT).encode("utf-8")
    (data_dir / "channels.json").write_bytes(channels_raw)
    (data_dir / "channels.draft.json").write_bytes(draft_raw)

    _start_and_stop()

    assert scheduler._state["last_auto_run"] is not None, "the scheduler's first pass ran"
    # ...and finished: it read channels.json (a live channel), then failed to index
    # the unreachable Tunarr.
    last = scheduler._state["last_cycle"]
    assert last is not None
    assert (last.get("error") or "").startswith("library index failed"), last

    assert (data_dir / "channels.json").read_bytes() == channels_raw
    assert (data_dir / "channels.draft.json").read_bytes() == draft_raw
    assert b'"plex"' not in (data_dir / "channels.json").read_bytes()
