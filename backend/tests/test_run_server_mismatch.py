"""test_run_server_mismatch.py — the web app sends the server it shows, and a step whose
export or lineup is for another server is refused with nothing changed (#36).

Runs the real routes, export.py and create.py against the fake Plex and Tunarr.
"""

import asyncio
import json

import pytest
from fastapi import HTTPException

import channel_engine
import scheduler
from conftest import movie
from routers import config_router
from test_deploy_failures import _names, _numbers, lock  # noqa: F401 (fixture)
from test_server_split_failures import (OTHER, _draft, _in_tunarr, _on, _saved,  # noqa: F401
                                        _text, _world, both_ways, two)
from test_unrecorded_channels import _airs, _source_of, _stranger

NAMES = channel_engine.SERVER_NAMES


def _files(app):
    return {p.name: p.read_bytes() for p in app.data.iterdir() if p.is_file()}


def _nuke_request(app, channels, server):
    return app.pr.run_deploy_selective(app.pr.DeployRequest(server=server, selections=[
        app.pr.DeploySelection(original_number=c["number"], deploy_number=c["number"], include=True)
        for c in channels]))


def _validate(app, server):
    return app.pr.validate(file=None, append=True, server=server, content=json.dumps(
        [{"number": 9, "name": "AI", "shuffle": "shuffle", "content": ["Aliens"]}]))


def _new(server):
    return [_on(server, 1, "A"), _on(server, 2, "B")]


# Each step that uses a lineup, asked for on behalf of `server` (None = not sent).
STEPS = {
    "validate": lambda app, on, server: _validate(app, server),
    "probe": lambda app, on, server: app.pr.run_probe(None, "", server),
    "nuke": lambda app, on, server: _nuke_request(app, _new(on), server),
    "edit": lambda app, on, server: app.pr.run_surgical_deploy(server),
    "nuke preview": lambda app, on, server: _preview(app, "nuke", server),
    "edit preview": lambda app, on, server: _preview(app, "edit", server),
}
steps = pytest.mark.parametrize("step", STEPS)


async def _preview(app, mode, server):
    return app.pr.deploy_preview(app.pr.DeployPreviewRequest(mode=mode, server=server))


def _deployed(app, server):
    """One channel of each server, deployed and recorded, and a new lineup for `server`."""
    old = [_on("plex", 11, "Plex Old"), _on("jellyfin", 12, "Jelly Old")]
    w = app.use(_world(existing_channels=_in_tunarr(*old)))
    for ch, kind in zip(old, ("plex", "jellyfin")):
        w.programming[f"t-{ch['number']}"] = _airs(_source_of(w, kind))
    app.write("channels.json", {"channels": old})
    _draft(app, server, _new(server))
    return w


# ── Refused, and accepted ──────────────────────────────────────────────────────

@steps
@both_ways
def test_a_lineup_for_another_server_is_refused_and_nothing_changes(two, server, step):
    asked = OTHER[server]
    w = _deployed(two, server)
    before = _files(two)
    with pytest.raises(HTTPException) as e:
        asyncio.run(STEPS[step](two, server, asked))
    assert e.value.status_code == 400
    assert f"lineup waiting to be deployed is for {NAMES[server]}" in e.value.detail
    assert f"run is for {NAMES[asked]}" in e.value.detail \
        and f"Go back to Setup and build a new lineup for {NAMES[asked]}" in e.value.detail
    assert w.requests == [] and _files(two) == before


@steps
@pytest.mark.parametrize("sent", [True, False], ids=["matching", "not sent"])
@both_ways
def test_a_matching_or_absent_server_goes_on(two, server, sent, step):
    w = _deployed(two, server)
    reply = asyncio.run(STEPS[step](two, server, server if sent else None))
    if step == "validate":
        assert reply["ok"] and reply["added"] == 1
    if step in ("probe", "nuke", "edit"):
        assert two.drain(reply)[-1]["returncode"] == 0
    if step in ("nuke", "edit"):
        assert {"A", "B"} <= _names(w)
        assert {"plex": "Jelly Old", "jellyfin": "Plex Old"}[server] in _names(w)


@pytest.mark.parametrize("step", ["nuke", "edit"])
@pytest.mark.parametrize("meanwhile", ["lineup swapped", "server removed"])
def test_a_waiting_deploy_checks_the_server_again(two, step, meanwhile):
    w = _deployed(two, "jellyfin")

    async def go():
        async with scheduler.deploy_lock:
            response = await STEPS[step](two, "jellyfin", "jellyfin")

            async def drain():
                return [json.loads(c[6:]) async for c in response.body_iterator]
            waiting = asyncio.create_task(drain())
            await asyncio.sleep(0.01)
            if meanwhile == "lineup swapped":
                _draft(two, "plex", _new("plex"))
            else:
                two.config({})
            before = _files(two)
        return before, await waiting
    before, events = asyncio.run(go())
    assert events[-1]["returncode"] == 1 and w.writes() == []
    assert _files(two) == before
    if step == "edit" and meanwhile == "lineup swapped":
        assert "lineup waiting to be deployed is for Plex" in _text(events)
    if meanwhile == "server removed":
        assert "Jellyfin isn't set up" in _text(events)


def test_a_lineup_swapped_while_the_edit_finishes_another_deploy_is_refused(two, monkeypatch):
    """The first check passed; the lineup is read once more after the interrupted deploy."""
    w = _deployed(two, "plex")
    monkeypatch.setattr(two.pr, "_interrupted_elsewhere", lambda server: True)

    def swap(*a):
        _draft(two, "jellyfin", _new("jellyfin"))
        return []
    monkeypatch.setattr(two.pr, "_record_interrupted_elsewhere", swap)
    events = two.drain(asyncio.run(two.pr.run_surgical_deploy("plex")))
    assert events[-1]["returncode"] == 1 and "is for Jellyfin" in _text(events)
    assert w.writes() == []


# ── The maintainer's case, and the way out ─────────────────────────────────────

def _shown():
    return config_router.config_status()["run_server"]


def _compose(app, server):
    app.pr.compose_channels(app.pr.ComposeRequest(server=server, start=1, specs=[
        app.pr.CandidateSpec(kind="genre", genre="Action")]))


@pytest.fixture
def screen(two, monkeypatch):
    monkeypatch.setattr(config_router, "DATA_DIR", two.data)
    return two


def test_screen_says_plex_but_the_export_was_jellyfin(screen, seed):
    """Both set up, a CLI Jellyfin export and its lineup left behind. Every step is refused,
    and running Export again is all it takes: the Nuke then wipes Plex's channel only."""
    app, w = screen, _deployed(screen, "jellyfin")
    seed([movie("Aliens", 1986, "Action")])
    app.write("export_summary.json", {"movies": 1, "server": "jellyfin"})
    shown = _shown()
    assert shown == "plex"
    before = _files(app)
    with pytest.raises(HTTPException) as e:
        _compose(app, shown)
    assert e.value.status_code == 400 and "run Export for Plex first" in e.value.detail
    with pytest.raises(HTTPException):
        asyncio.run(_nuke_request(app, _new("jellyfin"), shown))
    assert _files(app) == before and w.writes() == []

    export = app.drain(asyncio.run(app.pr.run_export(app.pr.ExportOptions(server=shown))))
    assert export[-1]["returncode"] == 0, _text(export)
    assert channel_engine.export_server(app.data) != "jellyfin"
    _compose(app, shown)
    lineup = app.read("channels.draft.json")
    assert "server" not in lineup and lineup["channels"]
    asyncio.run(_validate(app, shown))
    lineup = app.read("channels.draft.json")["channels"]
    events = app.drain(asyncio.run(_nuke_request(app, lineup, shown)))
    assert events[-1]["returncode"] == 0, _text(events)
    assert "Jelly Old" in _names(w) and "Plex Old" not in _names(w)


# ── Collections only: no export, no compose ────────────────────────────────────

def _collect(app, server, number=80):
    return app.pr.apply_collections(
        [app.pr.CollectionSelection(name="Picks", channel_number=number, include=True)], server)


def test_collections_only_starts_over_from_a_leftover_jellyfin_lineup(two):
    two.use(_world())
    _draft(two, "jellyfin", _new("jellyfin"))
    assert two.pr.get_draft("plex")["channels"] == []       # so numbering starts over too
    assert len(two.pr.get_draft("jellyfin")["channels"]) == len(two.pr.get_draft(None)["channels"]) == 2
    assert _collect(two, "plex") == {"ok": True, "added": 1, "replaced": "Jellyfin"}
    draft = two.read("channels.draft.json")
    assert "server" not in draft and _numbers(draft["channels"]) == {"Picks": 80}
    asyncio.run(_preview(two, "nuke", "plex"))              # not refused


@pytest.mark.parametrize("server", ["plex", None])
def test_collections_still_join_a_plex_lineup(two, server):
    _draft(two, "plex", _new("plex"))
    assert len(two.pr.get_draft(server)["channels"]) == 2
    assert _collect(two, server) == {"ok": True, "added": 1}
    assert _numbers(two.read("channels.draft.json")["channels"]) == {"A": 1, "B": 2, "Picks": 80}


def test_collections_are_refused_on_a_jellyfin_run(two):
    _draft(two, "jellyfin", _new("jellyfin"))
    before = _files(two)
    with pytest.raises(HTTPException) as e:
        _collect(two, "jellyfin")
    assert e.value.status_code == 400 and "Collections come from Plex" in e.value.detail
    assert _files(two) == before


# ── Plex-only setups ───────────────────────────────────────────────────────────

PLEX_SETUPS = {
    "url and token": {},
    "plex_servers": {"plex_url": "", "plex_token": "",
                     "plex_servers": [{"name": "A", "url": "http://a.test", "token": ""}]},
    "blank token": {"plex_token": ""},
    "nothing": {"plex_url": "", "plex_token": ""},
}


@pytest.mark.parametrize("setup", PLEX_SETUPS)
def test_a_plex_only_setup_never_gets_a_new_400(app, monkeypatch, setup):
    monkeypatch.setattr(config_router, "DATA_DIR", app.data)
    app.config(PLEX_SETUPS[setup])
    status, cfg = config_router.config_status(), app.pr._load_config()
    assert status["configured"] is ("plex" in channel_engine.configured_servers(cfg))   # one rule
    assert status["run_server"] == "plex"
    assert app.pr._requested_server("plex") == app.pr._build_server("plex") == "plex"
    _draft(app, "plex", _new("plex"))
    app.pr._refuse_other_server(app.read("channels.draft.json"), "plex")
    with pytest.raises(HTTPException):
        app.pr._requested_server("jellyfin")

    seen = []

    async def stream(script, args, tag):
        seen.append([script, *args])
        yield "data: {}\n\n"
    monkeypatch.setattr(app.pr, "_stream", stream)
    app.drain(asyncio.run(app.pr.run_export(app.pr.ExportOptions(server="plex"))))
    assert seen == [["export.py"]]              # the arguments it always had


# ── The record, and the line about kept channels ───────────────────────────────

@both_ways
@pytest.mark.parametrize("number,name,wiped", [
    (5, "Mixed", True), (5, "Another", False), (6, "Mixed", False)])
def test_only_number_and_name_together_make_a_mixed_channel_ours(two, server, number, name, wiped):
    w = two.use(_world())
    _stranger(w, 5, "Mixed", _source_of(w, server), _source_of(w, OTHER[server]))
    two.write("channels.json", {"channels": [_on(server, number, name)]})
    _draft(two, server, _new(server))
    events = two.drain(asyncio.run(_nuke_request(two, _new(server), server)))
    assert events[-1]["returncode"] == 0
    assert ("Mixed" not in _names(w)) is wiped


@both_ways
def test_the_keeping_line_only_names_another_server_when_tunarr_does(two, server):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    _stranger(w, 6, "Lost", "gone")
    _stranger(w, 7, "Partly", _source_of(w, server), missing=1)
    _draft(two, server, _new(server))
    events = two.drain(asyncio.run(_nuke_request(two, _new(server), server)))
    lines = [e["text"] for e in events if e.get("text", "").startswith("Keeping")]
    assert lines == [
        "Keeping 1 channel(s) that play from another media server, though channels.json "
        "doesn't say so: #5 Theirs",
        "Keeping 2 channel(s) because Tunarr doesn't say which media server everything on them "
        "plays from: #6 Lost, #7 Partly"]
