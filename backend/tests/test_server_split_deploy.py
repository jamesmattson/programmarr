"""test_server_split_deploy.py — a deploy is for ONE server and never touches the other's (#36).

channels.json holds every deployed channel of both servers ("server": "jellyfin" =
Jellyfin, no tag = Plex). A run — Add/Edit (surgical) or Nuke (deploy-selective) — is
for the draft's server only:

  - Add/Edit classifies only against that server's deployed channels and managed_names,
    so a same-named channel of the other server is a separate channel (a create), and
    the other server's channels are never updated or deleted.
  - Nuke protects the other server's channels in Tunarr (even when that server is no
    longer set up), keeps them in channels.json, and numbering steps over them.
  - Planner memory is per server: Plex keeps planner_state.json; Jellyfin gets
    planner_state.jellyfin.json.
  - The draft's top-level "server" run tag never reaches channels.json.

Plex-only setups must be byte-identical; the Plex snapshot tests pin that end to end.
"""

import asyncio
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_blocks
from conftest import movie
from test_channel_server_resolve import (BOTH_CFG, JELLY, PLEX, FakeTunarr,  # noqa: F401
                                         tunarr)

PLEX_ONLY_CFG = {k: v for k, v in BOTH_CFG.items() if not k.startswith("jellyfin")}
JELLY_ONLY_CFG = {k: v for k, v in BOTH_CFG.items() if not k.startswith("plex")}


def _plex(number, name, content=None, **extra):
    return {"number": number, "name": name, "shuffle": "ordered",
            "content": content if content is not None else [f"{name} title"], **extra}


def _jf(number, name, content=None, **extra):
    return _plex(number, name, content, server="jellyfin", **extra)


def _dump(obj):
    # Exactly how the routes write channels.json.
    return json.dumps(obj, indent=2, ensure_ascii=False)


@pytest.fixture
def env(pr, monkeypatch):
    """The pipeline router in a temp DATA_DIR, with create.py runs recorded instead of
    launched: each run yields a done event (returncode 0) and is recorded with its args
    and the channels of the --json file it was given."""
    import channel_engine
    data = pr._test_data_dir
    runs = []

    async def fake_stream(script, args, tag):
        rec = {"script": script, "args": list(args), "tag": tag, "channels": None}
        if "--json" in args:
            p = data / args[args.index("--json") + 1]
            if p.exists():
                rec["channels"] = json.loads(p.read_text(encoding="utf-8")).get("channels")
        runs.append(rec)
        yield f"data: {json.dumps({'type': 'start', 'cmd': script, 'log': tag})}\n\n"
        yield f"data: {json.dumps({'type': 'done', 'returncode': 0, 'log': tag})}\n\n"

    monkeypatch.setattr(pr, "_stream", fake_stream)
    # test_probe.py replaces _locked_stream for good; route it to the recorder here too.
    monkeypatch.setattr(pr, "_locked_stream", fake_stream)
    monkeypatch.setattr(channel_engine, "load_franchise_index", lambda d: {})
    monkeypatch.setattr(channel_engine, "api", FakeTunarr([PLEX, JELLY]).api)

    class Env:
        pass

    e = Env()
    e.pr, e.data, e.runs = pr, data, runs

    def write(name, obj):
        (data / name).write_text(_dump(obj), encoding="utf-8")

    def read(name):
        p = data / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def config(cfg):
        write("config.json", cfg)

    def drain(response):
        async def _all():
            return [c async for c in response.body_iterator]
        return "".join(asyncio.run(_all()))

    e.write, e.read, e.config, e.drain = write, read, config, drain
    return e


# Every Nuke asks create.py to say what it did (#49).
RESULT_ARGS = ["--result", "deploy_result.json"]


def _channels_file(channels):
    return {"channels": channels, "orphaned": [], "suggested_channels": []}


# ── numbering ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("skip", [None, set(), []])
def test_assign_numbers_without_skip_is_unchanged(skip):
    order = channel_blocks.resolve_order(None)
    counts = {"marathon": 3, "movie": 2, "franchise": 1}
    expected = {"marathon": [5, 6, 7], "movie": [8, 9], "franchise": [10]}
    assert channel_blocks.assign_numbers(order, counts, 5) == expected
    assert channel_blocks.assign_numbers(order, counts, 5, skip=skip) == expected


def test_assign_numbers_steps_over_skipped_numbers():
    out = channel_blocks.assign_numbers(["marathon", "movie"], {"marathon": 3, "movie": 2},
                                        1, skip={2, 4, 5})
    assert out == {"marathon": [1, 3, 6], "movie": [7, 8]}


# ── Add/Edit (surgical deploy) ───────────────────────────────────────────────────

def test_jellyfin_draft_named_like_a_plex_channel_is_a_create(env, tunarr):
    """A Jellyfin channel with the same name as a deployed Plex channel is a separate
    channel: created, never an update-in-place of the Plex one."""
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY], channels=[{"id": "t1", "number": 1, "name": "Heat Movies"}])
    plex_ch = _plex(1, "Heat Movies", ["Heat"])
    env.write("channels.json", _channels_file([plex_ch]))
    env.write("planner_state.json", {"managed_names": ["Heat Movies"]})
    env.write("channels.draft.json", {**_channels_file([_jf(2, "Heat Movies", ["Heat", "Alien"])]),
                                      "server": "jellyfin"})

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out and "1 create, 0 delete, 0 update" in out
    # Nothing written to the Plex channel in Tunarr: no update, no delete.
    assert [c for c in fake.calls if c[0] != "GET"] == []
    creates = [r for r in env.runs if r["tag"] == "surgical_create"]
    assert [c["name"] for c in creates[0]["channels"]] == ["Heat Movies"]
    assert creates[0]["channels"][0]["server"] == "jellyfin"
    assert "--no-delete" in creates[0]["args"]
    saved = env.read("channels.json")
    assert "server" not in saved
    assert saved["channels"] == [plex_ch, _jf(2, "Heat Movies", ["Heat", "Alien"])]
    # Provenance went to Jellyfin's own memory; Plex's is untouched.
    assert env.read("planner_state.jellyfin.json") == {"managed_names": ["Heat Movies"]}
    assert env.read("planner_state.json") == {"managed_names": ["Heat Movies"]}


def test_plex_run_never_deletes_a_jellyfin_channel(env, tunarr):
    """Even when the Jellyfin channel's name is in Plex's managed_names."""
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY], channels=[{"id": "t1", "number": 1, "name": "Keep"},
                                           {"id": "t2", "number": 2, "name": "Jelly Only"}])
    jelly = _jf(2, "Jelly Only")
    env.write("channels.json", _channels_file([_plex(1, "Keep"), jelly]))
    env.write("planner_state.json", {"managed_names": ["Keep", "Jelly Only"]})
    env.write("channels.draft.json", _channels_file([_plex(3, "Keep")]))

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out and "0 delete" in out
    assert ("DELETE", "/api/channels/t2") not in fake.calls
    assert not [r for r in env.runs if r["tag"] == "surgical_create"]
    assert env.read("channels.json")["channels"] == [_plex(1, "Keep"), jelly]
    assert env.read("planner_state.json") == {"managed_names": ["Keep"]}
    assert env.read("planner_state.jellyfin.json") is None


def test_jellyfin_run_never_deletes_a_plex_channel(env, tunarr):
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY], channels=[{"id": "t1", "number": 1, "name": "Plex Only"},
                                           {"id": "t2", "number": 2, "name": "Keep"}])
    plex = _plex(1, "Plex Only")
    env.write("channels.json", _channels_file([plex, _jf(2, "Keep")]))
    env.write("planner_state.jellyfin.json", {"managed_names": ["Keep", "Plex Only"]})
    env.write("channels.draft.json", {**_channels_file([_jf(3, "Keep")]), "server": "jellyfin"})

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out and "0 delete" in out
    assert ("DELETE", "/api/channels/t1") not in fake.calls
    assert env.read("channels.json")["channels"] == [plex, _jf(2, "Keep")]
    assert env.read("planner_state.jellyfin.json") == {"managed_names": ["Keep"]}
    assert env.read("planner_state.json") is None


def test_jellyfin_run_deletes_its_own_removed_channel(env, tunarr):
    """The split still lets a run delete what it owns — only the other server is off-limits."""
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY], channels=[{"id": "t1", "number": 1, "name": "Gone"},
                                           {"id": "t2", "number": 2, "name": "Gone"}])
    env.write("channels.json", _channels_file([_plex(1, "Gone"), _jf(2, "Gone")]))
    env.write("planner_state.jellyfin.json", {"managed_names": ["Gone"]})
    env.write("channels.draft.json", {**_channels_file([]), "server": "jellyfin"})

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out
    assert ("DELETE", "/api/channels/t2") in fake.calls
    assert ("DELETE", "/api/channels/t1") not in fake.calls
    assert env.read("channels.json")["channels"] == [_plex(1, "Gone")]


def test_surgical_create_on_another_servers_number_is_refused(env, tunarr):
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY])
    env.write("channels.json", _channels_file([_jf(2, "Jelly")]))
    env.write("channels.draft.json", _channels_file([_plex(2, "New Plex")]))
    with pytest.raises(HTTPException) as e:
        asyncio.run(env.pr.run_surgical_deploy())
    assert e.value.status_code == 400 and "#2" in e.value.detail
    assert fake.calls == [] and env.runs == []
    assert env.read("channels.draft.json") is not None


def test_plex_only_noop_deploy_keeps_channels_json_byte_identical(env, tunarr):
    env.config(PLEX_ONLY_CFG)
    fake = tunarr([PLEX])
    channels = [_plex(1, "Cheers 24/7", ["Cheers"]), _plex(2, "Hand Made", ["Heat"])]
    before = _dump(_channels_file(channels))
    (env.data / "channels.json").write_text(before, encoding="utf-8")
    env.write("planner_state.json", {"managed_names": ["Cheers 24/7"]})
    env.write("channels.draft.json", _channels_file([_plex(3, "Cheers 24/7", ["Cheers"])]))

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out
    assert (env.data / "channels.json").read_text(encoding="utf-8") == before
    assert fake.calls == [] and env.runs == []
    assert env.read("planner_state.jellyfin.json") is None


def test_deploy_preview_lists_the_other_servers_channels_as_kept(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Heat"), _jf(2, "Heat")]))
    env.write("planner_state.json", {"managed_names": ["Heat"]})
    env.write("channels.draft.json", _channels_file([]))
    edit = env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="edit"))
    assert edit["delete"] == [{"number": 1, "name": "Heat"}]
    assert edit["foreign"] == [{"number": 2, "name": "Heat"}]
    nuke = env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="nuke"))
    assert nuke["delete"] == [{"number": 1, "name": "Heat"}]
    assert nuke["foreign"] == [{"number": 2, "name": "Heat"}]


# ── Planner memory per server ────────────────────────────────────────────────────

def test_planner_state_plex_default_uses_planner_state_json(env):
    env.config(BOTH_CFG)
    env.pr.save_planner_state({"activeGenres": {"Comedy": True}})
    assert env.read("planner_state.json") == {"activeGenres": {"Comedy": True}}
    assert env.read("planner_state.jellyfin.json") is None
    assert env.pr.get_planner_state() == {"activeGenres": {"Comedy": True}}


def test_planner_state_jellyfin_run_leaves_plex_file_untouched(env):
    env.config(BOTH_CFG)
    env.write("planner_state.json", {"managed_names": ["Plex One"]})
    before = (env.data / "planner_state.json").read_bytes()
    env.pr.save_planner_state({"activeGenres": {"Drama": True}}, server="jellyfin")
    assert env.read("planner_state.jellyfin.json") == {"activeGenres": {"Drama": True}}
    assert env.pr.get_planner_state(server="jellyfin") == {"activeGenres": {"Drama": True}}
    env.pr.delete_planner_state(server="jellyfin")
    assert env.read("planner_state.jellyfin.json") is None
    assert (env.data / "planner_state.json").read_bytes() == before
    assert env.pr.get_planner_state(server="plex") == {"managed_names": ["Plex One"]}


def test_planner_state_jellyfin_only_default_uses_jellyfin_file(env):
    env.config(JELLY_ONLY_CFG)
    env.pr.save_planner_state({"x": 1})
    assert env.read("planner_state.jellyfin.json") == {"x": 1}
    assert env.read("planner_state.json") is None
    assert env.pr.get_planner_state() == {"x": 1}
    env.pr.delete_planner_state()
    assert env.read("planner_state.jellyfin.json") is None


@pytest.mark.parametrize("server", ["emby", "jellyfin"])
def test_planner_state_bad_server_is_400(env, server):
    env.config(PLEX_ONLY_CFG)   # jellyfin isn't set up here, emby is unknown
    for call in (lambda: env.pr.get_planner_state(server=server),
                 lambda: env.pr.save_planner_state({}, server=server),
                 lambda: env.pr.delete_planner_state(server=server)):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 400
    assert env.read("planner_state.json") is None


# ── Nuke (deploy-selective) ──────────────────────────────────────────────────────

def _nuke(env, draft, protected=()):
    env.write("channels.draft.json", draft)
    sels = [env.pr.DeploySelection(original_number=c["number"], deploy_number=c["number"],
                                   include=True) for c in draft["channels"]]
    return env.drain(asyncio.run(env.pr.run_deploy_selective(
        env.pr.DeployRequest(selections=sels, protected_numbers=list(protected)))))


@pytest.mark.parametrize("cfg", [BOTH_CFG, PLEX_ONLY_CFG], ids=["both", "jellyfin_removed"])
def test_plex_nuke_protects_and_keeps_jellyfin_channels(env, cfg):
    env.config(cfg)
    jelly = [_jf(2, "Jelly A"), _jf(5, "Jelly B")]
    env.write("channels.json", _channels_file([_plex(1, "Old Plex"), *jelly]))
    env.write("planner_state.json", {"managed_names": ["Old Plex"]})

    out = _nuke(env, _channels_file([_plex(1, "New A"), _plex(3, "New B")]))

    assert '"returncode": 0' in out
    deploy = [r for r in env.runs if r["tag"] == "deploy"][0]
    assert deploy["args"] == ["--json", "deploy_temp.json", "--protect", "2,5", *RESULT_ARGS]
    saved = env.read("channels.json")
    assert "server" not in saved
    assert saved["channels"] == [_plex(1, "New A"), jelly[0], _plex(3, "New B"), jelly[1]]
    assert env.read("planner_state.json") == {"managed_names": ["New A", "New B"]}
    assert env.read("planner_state.jellyfin.json") is None


def test_nuke_merges_user_protected_numbers_with_the_other_servers(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Keep Me"), _jf(4, "Jelly")]))
    out = _nuke(env, _channels_file([_plex(2, "New")]), protected=[1])
    assert '"returncode": 0' in out
    deploy = [r for r in env.runs if r["tag"] == "deploy"][0]
    assert deploy["args"][-4:] == ["--protect", "1,4", *RESULT_ARGS]
    nums = [c["number"] for c in env.read("channels.json")["channels"]]
    assert nums == [1, 2, 4]


def test_jellyfin_nuke_protects_plex_and_strips_the_run_tag(env):
    env.config(BOTH_CFG)
    plex = _plex(1, "Plex A")
    env.write("channels.json", _channels_file([plex, _jf(2, "Old Jelly")]))
    env.write("planner_state.json", {"managed_names": ["Plex A"]})

    out = _nuke(env, {**_channels_file([_jf(3, "New Jelly")]), "server": "jellyfin"})

    assert '"returncode": 0' in out
    deploy = [r for r in env.runs if r["tag"] == "deploy"][0]
    assert deploy["args"][-4:] == ["--protect", "1", *RESULT_ARGS]
    saved = env.read("channels.json")
    assert "server" not in saved
    assert saved["channels"] == [plex, _jf(3, "New Jelly")]
    assert env.read("planner_state.jellyfin.json") == {"managed_names": ["New Jelly"]}
    assert env.read("planner_state.json") == {"managed_names": ["Plex A"]}


def test_nuke_on_another_servers_number_is_refused(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_jf(1, "Jelly")]))
    out = _nuke(env, _channels_file([_plex(1, "New")]))
    assert "Channel number(s) #1 already belong" in out and '"returncode": 1' in out
    assert env.runs == [] and env.read("deploy_temp.json") is None
    assert env.read("channels.draft.json") is not None


def test_plex_only_nuke_args_are_unchanged(env):
    env.config(PLEX_ONLY_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Old")]))
    _nuke(env, _channels_file([_plex(1, "New")]))
    assert env.runs[0]["args"] == ["--json", "deploy_temp.json", *RESULT_ARGS]
    assert env.read("channels.json") == _channels_file([_plex(1, "New")])


def test_probe_preview_protects_the_other_servers_channels(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_jf(3, "Jelly"), _plex(1, "Plex")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    env.drain(asyncio.run(env.pr.run_probe(from_channel=None, protected="")))
    assert env.runs[-1]["args"] == ["--probe", "--json", "channels.draft.json", "--protect", "3"]
    env.drain(asyncio.run(env.pr.run_probe(from_channel=None, protected="7")))
    assert env.runs[-1]["args"][-2:] == ["--protect", "3,7"]


def test_plex_only_probe_args_are_unchanged(env):
    env.config(PLEX_ONLY_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Plex")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    env.drain(asyncio.run(env.pr.run_probe(from_channel=None, protected="")))
    assert env.runs[-1]["args"] == ["--probe", "--json", "channels.draft.json"]


# ── compose / AI extras number around the other server ───────────────────────────

def test_compose_nuke_numbering_skips_the_other_servers_numbers(env, seed):
    env.config(PLEX_ONLY_CFG)   # Jellyfin no longer set up: its channels still keep their numbers
    seed([movie("Funny", genres="Comedy"), movie("Scary", genres="Horror"),
          movie("Sad", genres="Drama")])
    env.write("channels.json", _channels_file([_jf(1, "J1"), _jf(3, "J3")]))
    req = env.pr.ComposeRequest(specs=[env.pr.CandidateSpec(kind="genre", genre=g)
                                       for g in ("Comedy", "Horror", "Drama")], start=1)
    out = env.pr.compose_channels(req)
    assert [c["number"] for c in out["channels"]] == [2, 4, 5]


def test_compose_plex_only_numbering_is_unchanged(env, seed):
    env.config(PLEX_ONLY_CFG)
    seed([movie("Funny", genres="Comedy"), movie("Scary", genres="Horror")])
    env.write("channels.json", _channels_file([_plex(1, "P1"), _plex(2, "P2")]))
    req = env.pr.ComposeRequest(specs=[env.pr.CandidateSpec(kind="genre", genre=g)
                                       for g in ("Comedy", "Horror")], start=1)
    assert [c["number"] for c in env.pr.compose_channels(req)["channels"]] == [1, 2]


def test_ai_extras_skip_the_other_servers_numbers(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_jf(2, "Jelly")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "Base")]))
    out = asyncio.run(env.pr.validate(file=None, content=json.dumps([
        {"number": 2, "name": "AI One", "shuffle": "shuffle", "content": ["X"]},
        {"number": 1, "name": "AI Two", "shuffle": "shuffle", "content": ["Y"]},
    ]), append=True, server=None))
    assert [c["number"] for c in out["channels"]] == [1, 3, 4]


# ── an unreadable channels.json stops every deploy path (409) ─────────────────────

def _corrupt_record(env):
    (env.data / "channels.json").write_text("{not json", encoding="utf-8")


@pytest.mark.parametrize("cfg", [BOTH_CFG, PLEX_ONLY_CFG], ids=["both", "plex_only"])
def test_nuke_refuses_an_unreadable_channels_json(env, cfg):
    env.config(cfg)
    _corrupt_record(env)
    with pytest.raises(HTTPException) as e:
        _nuke(env, _channels_file([_plex(1, "New")]))
    assert e.value.status_code == 409 and "channels.json can't be read" in e.value.detail
    assert env.runs == [] and env.read("deploy_temp.json") is None


def test_probe_and_previews_refuse_an_unreadable_channels_json(env):
    env.config(BOTH_CFG)
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    _corrupt_record(env)
    for call in (lambda: asyncio.run(env.pr.run_probe(from_channel=None, protected="")),
                 lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="nuke")),
                 lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="edit")),
                 lambda: asyncio.run(env.pr.run_surgical_deploy())):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 409
    assert env.runs == []


def test_missing_channels_json_still_means_no_channels(env):
    env.config(BOTH_CFG)
    out = _nuke(env, _channels_file([_plex(1, "New")]))
    assert '"returncode": 0' in out
    assert env.runs[0]["args"] == ["--json", "deploy_temp.json", *RESULT_ARGS]
    assert env.read("channels.json") == _channels_file([_plex(1, "New")])


def test_reconcile_never_drops_kept_channels_when_the_record_cant_be_reread(env):
    """A record that turns unreadable mid-deploy: reconcile raises and leaves the file
    alone rather than writing a channels.json without the other server's channels."""
    env.config(BOTH_CFG)
    env.write("deploy_temp.json", _channels_file([_plex(1, "New")]))
    _corrupt_record(env)
    with pytest.raises(HTTPException):
        env.pr._reconcile_channels_json([])
    assert (env.data / "channels.json").read_text(encoding="utf-8") == "{not json"


def test_compose_still_works_over_an_unreadable_channels_json(env, seed):
    # Numbering a draft isn't a deploy: it carries on; the deploy will refuse later.
    env.config(PLEX_ONLY_CFG)
    seed([movie("Funny", genres="Comedy")])
    _corrupt_record(env)
    req = env.pr.ComposeRequest(specs=[env.pr.CandidateSpec(kind="genre", genre="Comedy")], start=1)
    assert [c["number"] for c in env.pr.compose_channels(req)["channels"]] == [1]


# ── a draft mixing servers is refused (400) ───────────────────────────────────────

MIXED_JELLY_DRAFT = {**_channels_file([_jf(1, "Jelly Comedy"),
                                       _plex(2, "Action Classics",
                                             [{"collection": "Action Classics"}])]),
                     "server": "jellyfin"}


def test_mixed_draft_is_refused_everywhere(env, tunarr):
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY])
    env.write("channels.json", _channels_file([]))
    env.write("channels.draft.json", MIXED_JELLY_DRAFT)
    calls = (lambda: asyncio.run(env.pr.run_surgical_deploy()),
             lambda: _nuke(env, MIXED_JELLY_DRAFT),
             lambda: asyncio.run(env.pr.run_probe(from_channel=None, protected="")),
             lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="edit")),
             lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="nuke")))
    for call in calls:
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 400
        assert "#2 Action Classics" in e.value.detail and "Jelly Comedy" not in e.value.detail
    assert fake.calls == [] and env.runs == []
    assert env.read("deploy_temp.json") is None
    assert env.read("channels.json") == _channels_file([])


def test_plex_draft_with_a_jellyfin_tagged_channel_is_refused(env):
    env.config(BOTH_CFG)
    with pytest.raises(HTTPException) as e:
        _nuke(env, _channels_file([_plex(1, "Plex"), _jf(2, "Stray Jelly")]))
    assert e.value.status_code == 400 and "#2 Stray Jelly" in e.value.detail
    assert env.runs == []


# ── what the Run page's Nuke wording reads ────────────────────────────────────────

def _status(env, monkeypatch):
    from routers import config_router
    monkeypatch.setattr(config_router, "DATA_DIR", env.data)
    return config_router.config_status()


def test_config_status_plex_only(env, monkeypatch):
    env.config(PLEX_ONLY_CFG)
    env.write("channels.json", _channels_file([_plex(1, "P")]))
    s = _status(env, monkeypatch)
    assert s["servers"] == ["plex"] and s["run_server"] == "plex"
    assert s["kept_channel_numbers"] == []


def test_config_status_lists_kept_channels_even_after_jellyfin_is_removed(env, monkeypatch):
    env.config(PLEX_ONLY_CFG)
    env.write("channels.json", _channels_file([_plex(1, "P"), _jf(4, "J"), _jf(2, "K")]))
    s = _status(env, monkeypatch)
    assert s["servers"] == ["plex"] and s["kept_channel_numbers"] == [2, 4]


def test_config_status_survives_an_unreadable_channels_json(env, monkeypatch):
    env.config(BOTH_CFG)
    _corrupt_record(env)
    s = _status(env, monkeypatch)
    assert s["servers"] == ["plex", "jellyfin"] and s["kept_channel_numbers"] == []


# ── channels parked by an aborted CLI AI import (channels.kept.json) ──────────────
# Outside Docker the web app and the CLI share channels.json: channels a CLI paste
# parked in the sidecar are kept and protected exactly like those in channels.json.

SIDECAR = "channels.kept.json"


def test_plex_nuke_protects_and_restores_parked_channels(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "LLM leftover")]))
    parked = [_jf(2, "Jelly A"), _jf(5, "Jelly B")]
    env.write(SIDECAR, _channels_file(parked))

    out = _nuke(env, _channels_file([_plex(1, "New A"), _plex(3, "New B")]))

    assert '"returncode": 0' in out
    deploy = [r for r in env.runs if r["tag"] == "deploy"][0]
    assert deploy["args"] == ["--json", "deploy_temp.json", "--protect", "2,5", *RESULT_ARGS]
    assert env.read("channels.json")["channels"] == [
        _plex(1, "New A"), parked[0], _plex(3, "New B"), parked[1]]
    assert env.read(SIDECAR) is None          # back in channels.json: settled


def test_nuke_on_a_parked_number_is_refused(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([]))
    env.write(SIDECAR, _channels_file([_jf(1, "Jelly")]))
    out = _nuke(env, _channels_file([_plex(1, "New")]))
    assert "Channel number(s) #1 already belong" in out and '"returncode": 1' in out
    assert env.runs == [] and env.read(SIDECAR) is not None
    assert env.read("channels.draft.json") is not None


def test_full_nuke_supersedes_this_servers_own_parked_channels(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_jf(4, "Jelly")]))
    env.write(SIDECAR, _channels_file([_plex(7, "Parked Plex")]))
    _nuke(env, _channels_file([_plex(1, "New")]))
    assert env.read(SIDECAR) is None


def test_nuke_keeping_channels_leaves_own_parked_channels_parked(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Keep")]))
    env.write(SIDECAR, _channels_file([_plex(7, "Parked Plex"), _jf(4, "Jelly")]))
    _nuke(env, _channels_file([_plex(2, "New")]), protected=[1])
    assert env.read(SIDECAR)["channels"] == [_plex(7, "Parked Plex")]
    assert [c["number"] for c in env.read("channels.json")["channels"]] == [1, 2, 4]


def test_probe_preview_protects_parked_channels(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "Plex")]))
    env.write(SIDECAR, _channels_file([_jf(3, "Jelly")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    env.drain(asyncio.run(env.pr.run_probe(from_channel=None, protected="")))
    assert env.runs[-1]["args"] == ["--probe", "--json", "channels.draft.json", "--protect", "3"]


def test_surgical_deploy_carries_parked_channels_through(env, tunarr):
    env.config(BOTH_CFG)
    fake = tunarr([PLEX, JELLY], channels=[{"id": "t1", "number": 1, "name": "Keep"}])
    env.write("channels.json", _channels_file([_plex(1, "Keep")]))
    parked_own = _plex(9, "Parked Plex")
    env.write(SIDECAR, _channels_file([_jf(2, "Jelly"), parked_own]))
    env.write("planner_state.json", {"managed_names": ["Keep"]})
    env.write("channels.draft.json", _channels_file([_plex(1, "Keep"), _plex(3, "New")]))

    out = env.drain(asyncio.run(env.pr.run_surgical_deploy()))

    assert '"returncode": 0' in out
    assert [c for c in fake.calls if c[0] == "DELETE"] == []
    assert env.read("channels.json")["channels"] == [
        _plex(1, "Keep"), _jf(2, "Jelly"), _plex(3, "New")]
    # Add/Edit isn't a full rebuild: the Plex channel parked by a Jellyfin paste stays.
    assert env.read(SIDECAR)["channels"] == [parked_own]


def test_surgical_create_on_a_parked_number_is_refused(env, tunarr):
    env.config(BOTH_CFG)
    tunarr([PLEX, JELLY])
    env.write("channels.json", _channels_file([]))
    env.write(SIDECAR, _channels_file([_jf(2, "Jelly")]))
    env.write("channels.draft.json", _channels_file([_plex(2, "New")]))
    with pytest.raises(HTTPException) as e:
        asyncio.run(env.pr.run_surgical_deploy())
    assert e.value.status_code == 400 and "#2" in e.value.detail


def test_deploy_preview_lists_parked_channels_as_kept(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "P")]))
    env.write(SIDECAR, _channels_file([_jf(6, "Parked Jelly")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "P")]))
    prev = env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="edit"))
    assert "Parked Jelly" in json.dumps(prev)


def test_compose_numbering_skips_parked_numbers(env):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([]))
    env.write(SIDECAR, _channels_file([_jf(1, "Jelly")]))
    assert env.pr._numbers_held_elsewhere("plex", strict=False) == {1}


@pytest.mark.parametrize("cfg", [BOTH_CFG, PLEX_ONLY_CFG], ids=["both", "plex_only"])
def test_unreadable_sidecar_is_a_409_on_every_deploy_path(env, cfg, tunarr):
    env.config(cfg)
    tunarr([PLEX, JELLY])
    env.write("channels.json", _channels_file([_plex(1, "P")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    (env.data / SIDECAR).write_text("{not json", encoding="utf-8")
    for call in (lambda: _nuke(env, _channels_file([_plex(1, "New")])),
                 lambda: asyncio.run(env.pr.run_probe(from_channel=None, protected="")),
                 lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="nuke")),
                 lambda: env.pr.deploy_preview(env.pr.DeployPreviewRequest(mode="edit")),
                 lambda: asyncio.run(env.pr.run_surgical_deploy())):
        with pytest.raises(HTTPException) as e:
            call()
        assert e.value.status_code == 409 and SIDECAR in e.value.detail
    assert env.runs == []
    # Compose numbering, like for channels.json, doesn't stop on it.
    assert env.pr._numbers_held_elsewhere("plex", strict=False) == set()


def test_config_status_lists_parked_channels(env, monkeypatch):
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_plex(1, "P"), _jf(4, "J")]))
    env.write(SIDECAR, _channels_file([_jf(2, "Parked"), _jf(4, "J old"), _plex(9, "Own")]))
    assert _status(env, monkeypatch)["kept_channel_numbers"] == [2, 4]
    (env.data / SIDECAR).write_text("{not json", encoding="utf-8")
    assert _status(env, monkeypatch)["kept_channel_numbers"] == [4]


def test_no_delete_nuke_leaves_own_parked_channels_parked(env):
    """--no-delete deletes nothing in Tunarr, so it isn't a full rebuild."""
    env.config(BOTH_CFG)
    env.write("channels.json", _channels_file([_jf(4, "Jelly")]))
    env.write(SIDECAR, _channels_file([_plex(7, "Parked Plex")]))
    env.write("channels.draft.json", _channels_file([_plex(1, "New")]))
    sels = [env.pr.DeploySelection(original_number=1, deploy_number=1, include=True)]
    out = env.drain(asyncio.run(env.pr.run_deploy_selective(
        env.pr.DeployRequest(selections=sels, no_delete=True))))
    assert '"returncode": 0' in out
    assert "--no-delete" in [r for r in env.runs if r["tag"] == "deploy"][0]["args"]
    assert env.read(SIDECAR)["channels"] == [_plex(7, "Parked Plex")]
