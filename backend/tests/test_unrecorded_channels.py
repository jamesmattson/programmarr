"""test_unrecorded_channels.py — a wipe never takes a channel of another media server that
no record here names, and the CLI can share the web app's record (#36).

The CLI and the web app may keep separate records, a run can be killed before it saves one,
and people make channels by hand. Runs the real routes, programmarr.py and create.py
against the fake Tunarr (plex_world.py), most both ways round.
"""

import asyncio
import csv
import json
import os
import sys
import threading

import pytest

import channel_engine
import create
import generate_from_collections
import generate_no_ai
import programmarr
from conftest import CSV_FIELDS, movie
from plex_world import PlexServer, World, _json
from test_deploy_failures import _ch, _names, _numbers, lock  # noqa: F401 (fixture)
from test_server_split_failures import (OTHER, SIDECAR, _draft, _in_tunarr, _nuke,  # noqa: F401
                                        _nuke_events, _on, _saved, _text, _world, both_ways, two)


def _airs(*sources, lineup=None, missing=0):
    """What Tunarr's GET /programming returns for a channel airing one program per source."""
    programs = {f"p{i}": {"type": "content", "id": f"p{i}", "program": {"mediaSourceId": s}}
                for i, s in enumerate(sources)}
    lineup = [{"type": "content", "id": p} for p in programs] if lineup is None else lineup
    return {"programs": programs, "lineup": lineup, "totalPrograms": len(lineup) + missing}


def _source_of(world, kind):
    return next(s["id"] for s in world.media_sources() if s["type"] == kind)


def _add_source(world, kind):
    class Other(PlexServer):
        def media_source(self, extra_libs=()):
            return {**super().media_source(extra_libs), "type": kind}
    world.servers.append(Other(kind, f"http://{kind}.test", "none", f"src-{kind}", kind, 1))
    return f"src-{kind}"


def _checked(world):
    """Channel ids whose programming was read, in order."""
    return [r["url"].split("/")[-2] for r in world.requests
            if r["method"] == "GET" and r["url"].endswith("/programming")]


def _peeked(world):
    """Channel ids asked for just one program, in order."""
    return [r["url"].split("/")[-2] for r in world.requests if r["url"].endswith("/programs?limit=1")]


def _deletes(world):
    return [w["url"].split("/")[-1] for w in world.writes()
            if w["method"] == "DELETE" and "/channels/" in w["url"]]


def _stranger(world, number, name, *sources, **kw):
    """Put a channel in Tunarr that nothing here recorded."""
    world.existing_channels += _in_tunarr({"number": number, "name": name})
    world.programming[f"t-{number}"] = _airs(*sources, **kw)


# ── The rule ───────────────────────────────────────────────────────────────────

FLEX = {"type": "flex", "duration": 1}


@pytest.mark.parametrize("programming,kept", [
    (_airs("own"), False),
    (_airs("own", "own2"), False),                                  # two servers of this type
    (_airs("other"), True),
    (_airs("own", "other"), True),                                  # mixed
    (_airs(), False),                                               # empty
    (_airs(lineup=[FLEX, FLEX]), False),
    (_airs("own", lineup=[{"type": "custom", "id": "p0"}, FLEX]), False),   # from a custom show
    (_airs("gone"), True),                                          # source not in Tunarr now
    (_airs(None), True), (_airs(""), True),
    (_airs(lineup=[{"type": "custom", "id": "lost"}]), True),       # a program Tunarr left out
    (_airs("own", missing=1), True),
    (_airs(lineup=[{"type": "redirect", "channel": "x"}]), True),
])
def test_what_counts_as_playing_from_another_server(programming, kept):
    assert channel_engine._plays_from_elsewhere(programming, {"own", "own2"}) is kept


# ── The web Nuke ───────────────────────────────────────────────────────────────

@both_ways
def test_nuke_keeps_the_other_servers_channel_only_the_cli_recorded(two, server):
    """The maintainer's report: the CLI's record is in another folder."""
    other = OTHER[server]
    w = two.use(_world())
    _stranger(w, 1, "Old", _source_of(w, server))
    _stranger(w, 5, "Cli Made", _source_of(w, other))
    _stranger(w, 6, "Own Leftover", _source_of(w, server))
    _stranger(w, 7, "Flex Only", lineup=[FLEX])
    two.write("channels.json", {"channels": [_on(server, 1, "Old")]})
    lineup = [_on(server, 1, "A"), _on(server, 2, "B")]
    _draft(two, server, lineup)
    events = _nuke_events(two, lineup)
    assert events[-1]["returncode"] == 0
    assert _numbers(w.all_channels()) == {"A": 1, "B": 2, "Cli Made": 5}
    assert "#5 Cli Made" in _text(events) and "Own Leftover" not in _text(events).split("Deleted")[0]
    assert _names_in(_saved(two)) == {"A", "B"}          # kept, not adopted
    assert sorted(_deletes(w)) == ["t-1", "t-6", "t-7"]
    # One read each, a tiny one for the recorded channel; then create.py's backup of what it wipes.
    assert _peeked(w) == ["t-1"]
    assert _checked(w) == ["t-5", "t-6", "t-7"] + ["t-1", "t-6", "t-7"]


def _names_in(channels):
    return {c["name"] for c in channels}


@both_ways
@pytest.mark.parametrize("kind", ["emby", "local"])
def test_nuke_keeps_channels_of_servers_programmarr_does_not_run_for(two, server, kind):
    w = two.use(_world())
    _stranger(w, 5, "Hand Made", _add_source(w, kind))
    _stranger(w, 6, "Mixed", _source_of(w, server), f"src-{kind}")
    _draft(two, server, [_on(server, 1, "A")])
    assert _nuke(two, [_on(server, 1, "A")])["returncode"] == 0
    assert _names(w) == {"A", "Hand Made", "Mixed"} and _deletes(w) == []


@both_ways
def test_a_number_and_name_must_both_match_the_record(two, server):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    two.write("channels.json", {"channels": [_on(server, 5, "Mine"), _on(server, 6, "Theirs")]})
    _draft(two, server, [_on(server, 1, "A")])
    assert _nuke(two, [_on(server, 1, "A")])["returncode"] == 0
    assert _names(w) == {"A", "Theirs"}


@both_ways
def test_nuke_onto_a_kept_unrecorded_number_is_refused(two, server):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    _draft(two, server, [_on(server, 5, "A")])
    events = _nuke_events(two, [_on(server, 5, "A")])
    assert events[-1]["returncode"] == 1 and "#5 already belong" in _text(events)
    assert w.writes() == []


@both_ways
@pytest.mark.parametrize("broken", ["/api/media-sources", "/api/channels",
                                    "/api/channels/t-5/programming", "odd shape"])
def test_nuke_stops_when_tunarr_cannot_be_read(two, server, broken):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    if broken == "odd shape":
        w.programming["t-5"] = {"programs": {}}
    else:
        w.broken[("GET", broken)] = 500
    two.write("channels.json", {"channels": [_on(server, 1, "Old")]})
    _draft(two, server, [_on(server, 1, "A")])
    before = {p.name: p.read_bytes() for p in two.data.glob("*.json")}
    events = _nuke_events(two, [_on(server, 1, "A")])
    assert events[-1]["returncode"] == 1 and "nothing was wiped or deployed" in _text(events)
    assert w.writes() == []
    assert {p.name: p.read_bytes() for p in two.data.glob("*.json")} == before


def test_one_type_of_server_means_no_channel_is_looked_at(app, lock):  # noqa: F811
    """Two Plex servers and nothing else: today's Nuke, plus one small read."""
    w = app.use(World(second_server=True))
    _stranger(w, 5, "Hand Made", "source-gone-from-tunarr")
    _draft(app, "plex", [_ch(1, "A")])
    assert app.pr._unrecorded_elsewhere("plex") == []
    assert [r["url"].split("/api/")[1] for r in w.requests] == ["media-sources"]
    assert _nuke(app, [_ch(1, "A")])["returncode"] == 0
    assert _names(w) == {"A"}


@both_ways
def test_nuke_for_the_other_server_after_the_app_was_killed_in_one(two, monkeypatch, server):
    """Killed before channels.json was written: only Tunarr knows what that Nuke made."""
    w = two.use(_world())
    first = [_on(server, 1, "Made1"), _on(server, 2, "Made2")]
    _draft(two, server, first)
    with monkeypatch.context() as m:
        m.setattr(two.pr, "_reconcile_channels_json", lambda *a, **k: None)
        assert _nuke(two, first)["returncode"] == 0
    assert _names(w) == {"Made1", "Made2"} and not (two.data / "channels.json").exists()
    then = [_on(OTHER[server], 3, "Next")]
    _draft(two, OTHER[server], then)
    assert _nuke(two, then)["returncode"] == 0
    assert _names(w) == {"Made1", "Made2", "Next"} and _names_in(_saved(two)) == {"Next"}
    # Their movies still play: the sweep leaves the custom shows of kept channels.
    assert len(w.custom_shows) == 3


# ── What the web app shows and numbers before a Nuke ───────────────────────────

@both_ways
def test_probe_and_preview_know_the_kept_channel(two, monkeypatch, server):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    _draft(two, server, [_on(server, 1, "A")])
    asked = []

    async def fake(script, args, tag):
        asked.append(args)
        yield 'data: {"type": "done", "returncode": 0}\n\n'
    monkeypatch.setattr(two.pr, "_locked_stream", fake)

    def probe(**kw):
        two.drain(asyncio.run(two.pr.run_probe(**{"from_channel": None, "protected": None, **kw})))
        return asked[-1]
    assert probe()[-2:] == ["--protect", "5"]
    w.requests.clear()
    assert "--protect" not in probe(from_channel="6")       # not in the wipe's reach
    assert probe(protected="5")[-1] == "5" and _checked(w) == []
    preview = two.pr.deploy_preview(two.pr.DeployPreviewRequest(mode="nuke"))
    assert [(c["number"], c["name"]) for c in preview["foreign"]] == [(5, "Theirs")]
    w.requests.clear()
    assert two.pr.deploy_preview(two.pr.DeployPreviewRequest(mode="edit"))["foreign"] == []
    assert w.requests == []

    w.broken[("GET", "/api/channels")] = None
    for ask in (probe, lambda: two.pr.deploy_preview(two.pr.DeployPreviewRequest(mode="nuke"))):
        with pytest.raises(two.pr.HTTPException) as e:
            ask()
        assert e.value.status_code == 502 and "the channel list" in e.value.detail


def _compose(app, seed, server, start=1):
    seed([movie(t, 1995, "Comedy") for t in "ABCD"] + [movie(t, 1985, "Horror") for t in "EFGH"])
    app.pr.compose_channels(app.pr.ComposeRequest(server=server, start=start, specs=[
        app.pr.CandidateSpec(kind="genre", genre=g) for g in ("Comedy", "Horror")]))
    return [c["number"] for c in app.read("channels.draft.json")["channels"]]


@both_ways
def test_compose_and_the_ai_step_number_around_kept_channels(two, seed, server):
    w = two.use(_world())
    _stranger(w, 1, "Theirs", _source_of(w, OTHER[server]))
    _stranger(w, 4, "Theirs Too", _source_of(w, OTHER[server]))
    assert _compose(two, seed, server) == [2, 3]
    asyncio.run(two.pr.validate(file=None, append=True, server=server, content=json.dumps(
        [{"number": 1, "name": "AI", "shuffle": "shuffle", "content": ["A"]}])))
    assert _numbers(two.read("channels.draft.json")["channels"])["AI"] == 5
    # Add/Edit starts above every channel, so none of them is looked at.
    w.requests.clear()
    assert _compose(two, seed, server, start=5) == [5, 6] and _checked(w) == []


@both_ways
def test_compose_works_while_tunarr_is_down(two, seed, server):
    w = two.use(_world())
    w.broken[("GET", "/api/media-sources")] = None
    assert _compose(two, seed, server) == [1, 2]


# ── The CLI ────────────────────────────────────────────────────────────────────

@pytest.fixture
def cli(two, tmp_path_factory, monkeypatch):
    """programmarr.py with a folder of its own, running the real scripts in-process."""
    home = tmp_path_factory.mktemp("cli")
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(home))
    monkeypatch.delenv("PROGRAMMARR_DATA")
    monkeypatch.setattr(programmarr, "SERVER", None)
    monkeypatch.setattr(programmarr, "ask_yn", lambda prompt, default="n": "Deploy" in prompt)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    (home / "config.json").write_bytes((two.data / "config.json").read_bytes())
    scripts = {"create.py": create, "generate_no_ai.py": generate_no_ai,
               "generate_from_collections.py": generate_from_collections}
    ran = []

    def run(cmd):
        ran.append(cmd)
        code = 0
        if cmd[0] in scripts:
            with monkeypatch.context() as m:
                m.chdir(programmarr.data_dir())
                m.setattr(sys, "argv", list(cmd))
                try:
                    scripts[cmd[0]].main()
                except SystemExit as e:
                    code = e.code if isinstance(e.code, int) else int(bool(e.code))
        return type("Done", (), {"returncode": code})
    monkeypatch.setattr(programmarr, "run", run)
    programmarr.home, programmarr.ran = home, ran
    return programmarr


def _put(folder, name, obj):
    (folder / name).write_text(obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8")


def _get(folder, name):
    return json.loads((folder / name).read_text(encoding="utf-8"))


def _library(folder):
    with open(folder / "plex_library.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        w.writeheader()
        w.writerows([movie(t, 1995, "Comedy") for t in ("Die Hard", "Aliens")])


@both_ways
def test_cli_wipe_all_keeps_the_channel_only_the_web_recorded(two, cli, server, capsys):
    w = two.use(_world())
    _stranger(w, 5, "Web Made", _source_of(w, OTHER[server]))
    _stranger(w, 6, "Own Leftover", _source_of(w, server))
    _put(cli.home, "channels.json", {"channels": [_on(server, 1, "A")]})
    assert cli.probe_and_deploy(extra_args=[], server=server)
    assert _numbers(w.all_channels()) == {"A": 1, "Web Made": 5}
    assert _get(cli.home, "channels.json") == {"channels": [_on(server, 1, "A")]}
    assert "#5 Web Made" in capsys.readouterr().out
    assert not (cli.home / cli.CLI_DEPLOY_FILE).exists()


@both_ways
def test_cli_preserve_below_only_looks_from_there_up(two, cli, server):
    w = two.use(_world())
    for n, name in ((3, "Low"), (20, "High")):
        _stranger(w, n, name, _source_of(w, OTHER[server]))
    _put(cli.home, "channels.json", {"channels": [_on(server, 12, "A")]})
    assert cli.probe_and_deploy(extra_args=["--from", "10"], server=server)
    assert cli.ran[-1][-2:] == ["--protect", "20"]
    assert _names(w) == {"Low", "High", "A"} and "t-3" not in _checked(w)


@both_ways
@pytest.mark.parametrize("broken", ["/api/media-sources", "/api/channels",
                                    "/api/channels/t-5/programming"])
def test_cli_stops_when_tunarr_cannot_be_read(two, cli, server, broken, capsys):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", _source_of(w, OTHER[server]))
    w.broken[("GET", broken)] = 500
    _put(cli.home, "channels.json", {"channels": [_on(server, 1, "A")]})
    assert cli.probe_and_deploy(extra_args=[], server=server) is False
    assert cli.ran == [] and w.writes() == []
    assert "Nothing was changed in Tunarr" in capsys.readouterr().out


@both_ways
def test_cli_stops_on_a_number_a_kept_channel_has(two, cli, server, capsys):
    """Also when they share the name: the new lineup is no record of what was deployed."""
    w = two.use(_world())
    _stranger(w, 5, "Movies", _source_of(w, OTHER[server]))
    _put(cli.home, "channels.json", {"channels": [_on(server, 5, "Movies")]})
    assert cli.probe_and_deploy(extra_args=[], server=server, recorded=[]) is False
    assert w.writes() == [] and "#5 Movies" in capsys.readouterr().out


@both_ways
def test_no_ai_workflow_numbers_around_kept_channels(two, cli, monkeypatch, server):
    w = two.use(_world())
    monkeypatch.setattr(cli, "SERVER", server)
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    _stranger(w, 1, "Theirs", _source_of(w, OTHER[server]))
    _library(cli.home)
    real = cli.run
    monkeypatch.setattr(cli, "run", lambda cmd: real(
        cmd + ["--types", "movies", "--min-items", "1"] if cmd[0] == "generate_no_ai.py" else cmd))
    cli.workflow_no_ai()
    made = [c for c in _get(cli.home, "channels.json")["channels"] if c.get("content")]
    assert made and 1 not in {c["number"] for c in made}
    assert _names_in(made) | {"Theirs"} == _names(w)


def test_no_ai_only_warns_when_tunarr_is_down(two, cli, capsys):
    w = two.use(_world())
    w.broken[("GET", "/api/media-sources")] = None
    _library(cli.home)
    assert cli.run(["generate_no_ai.py", "--types", "movies", "--min-items", "1"]).returncode == 0
    assert "WARNING: Could not read the media sources" in capsys.readouterr().out
    assert _get(cli.home, "channels.json")["channels"][0]["number"] == 1


def test_collections_number_around_kept_channels(two, cli):
    w = two.use(_world())
    _stranger(w, 80, "Theirs", "src-jf")
    _stranger(w, 3, "Below The Base", "src-jf")
    _put(cli.home, "channels.json", {"channels": []})
    assert cli.run(["generate_from_collections.py", "--apply", "--base", "80",
                    "--min-items", "1"]).returncode == 0
    numbers = [c["number"] for c in _get(cli.home, "channels.json")["channels"]]
    assert numbers and min(numbers) == 81 and _checked(w) == ["t-80"]


@both_ways
def test_llm_import_moves_off_kept_numbers(two, cli, monkeypatch, server):
    w = two.use(_world())
    monkeypatch.setattr(cli, "SERVER", server)
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: "prompt.md")
    _stranger(w, 1, "Movies", _source_of(w, OTHER[server]))     # same number AND name
    monkeypatch.setattr("builtins.input", lambda prompt="": _put(
        cli.home, "channels.json", "\n".join(json.dumps(_ch(n, name)) for n, name in
                                             ((1, "Movies"), (2, "B")))) if "ready" in prompt else "")
    cli.workflow_ai()
    assert sorted((c["number"], c["name"]) for c in w.all_channels()) == [
        (1, "Movies"), (2, "B"), (3, "Movies")]
    assert "t-1" not in _deletes(w)


# ── A record entry that isn't proof ────────────────────────────────────────────
# channels.json can name a channel that was never deployed (a run that stopped after
# generating), and it may share its number and name with another server's channel.

@both_ways
@pytest.mark.parametrize("sources,kept", [
    (["other"], True), (["gone"], True), (["other", "own"], False), (["own"], False), ([], False)])
def test_an_own_entry_only_counts_if_the_channel_plays_from_the_run_server(two, server, sources, kept):
    w = two.use(_world())
    ids = {"own": _source_of(w, server), "other": _source_of(w, OTHER[server])}
    _stranger(w, 5, "Movies", *[ids.get(s, s) for s in sources])
    two.write("channels.json", {"channels": [_on(server, 5, "Movies")]})
    _draft(two, server, [_on(server, 1, "A")])
    events = _nuke_events(two, [_on(server, 1, "A")])
    assert events[-1]["returncode"] == 0
    assert ("Movies" in _names(w)) is kept is ("#5 Movies" in _text(events).split("Deleting")[0])


@both_ways
@pytest.mark.parametrize("reply", [None, [], {}, {"result": []}, {"result": [{}]}, {"result": ["x"]},
                                   {"result": {}}])
def test_an_odd_tiny_read_means_the_full_one_never_exempt(two, monkeypatch, server, reply):
    w = two.use(_world())
    for n, kind in ((5, OTHER[server]), (6, server)):
        _stranger(w, n, "Movies", _source_of(w, kind))
    real = channel_engine.api
    monkeypatch.setattr(channel_engine, "api", lambda url, method, path, *a, **k: (
        reply if path.endswith("limit=1") else real(url, method, path, *a, **k)))
    keep = channel_engine.unrecorded_to_keep(
        "http://tunarr.test:8000", server, [_on(server, 5, "Movies"), _on(server, 6, "Movies")])
    assert [c["number"] for c in keep] == [5] and _checked(w) == ["t-5", "t-6"]


def _no_ai_run(cli, monkeypatch, server, on_generate=lambda: None):
    monkeypatch.setattr(cli, "SERVER", server)
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    _library(cli.home)
    real = cli.run

    def run(cmd):
        if cmd[0] != "generate_no_ai.py":
            return real(cmd)
        after = on_generate()
        done = real(cmd + ["--types", "movies", "--min-items", "1"])
        if after:
            after()
        return done
    with monkeypatch.context() as m:
        m.setattr(cli, "run", run)
        cli.workflow_no_ai()


def _tunarr_down_for_a_moment(world):
    world.broken[("GET", "/api/media-sources")] = None
    return world.broken.clear


@both_ways
def test_no_ai_rerun_after_a_failed_read_finishes_and_keeps_theirs(two, cli, monkeypatch, server, capsys):
    """The reviewer's case: the other server's channels have the very names the run makes."""
    w = two.use(_world())
    _no_ai_run(cli, monkeypatch, server)
    theirs = [(c["number"], c["name"]) for c in w.all_channels()]
    assert theirs
    w.created.clear(), w.programming.clear(), w.existing_channels.clear()
    (cli.home / "channels.json").unlink()
    for n, name in theirs:
        _stranger(w, n, name, _source_of(w, OTHER[server]))
    w.requests.clear()

    _no_ai_run(cli, monkeypatch, server, lambda: _tunarr_down_for_a_moment(w))
    assert w.writes() == [] and "Give them other numbers" in capsys.readouterr().out
    assert [(c["number"], c["name"]) for c in _get(cli.home, "channels.json")["channels"]] == theirs

    _no_ai_run(cli, monkeypatch, server)
    now = [(c["number"], c["name"]) for c in w.all_channels()]
    assert now[:len(theirs)] == theirs and len(now) == 2 * len(theirs)
    assert _deletes(w) == [] and "Keeping" in capsys.readouterr().out


@both_ways
def test_web_nuke_on_the_folder_a_stopped_cli_run_left(two, cli, monkeypatch, server):
    monkeypatch.setenv("PROGRAMMARR_DATA", str(two.data))
    w = two.use(_world())
    _stranger(w, 1, "Movies", _source_of(w, OTHER[server]))
    two.write("channels.json", {"channels": [_on(server, 1, "Movies")]})    # never deployed
    _draft(two, server, [_on(server, 1, "Movies")])
    assert _nuke(two, [_on(server, 1, "Movies")])["returncode"] == 1 and w.writes() == []
    lineup = [_on(server, 2, "Movies")]         # what building it again gives
    _draft(two, server, lineup)
    assert _nuke(two, lineup)["returncode"] == 0
    assert [(c["number"], c["name"]) for c in w.all_channels()] == [(1, "Movies"), (2, "Movies")]
    assert _saved(two) == lineup and "t-1" not in _deletes(w)


@both_ways
def test_web_lineup_built_while_tunarr_was_down_can_be_built_again(two, seed, server):
    w = two.use(_world())
    _stranger(w, 1, "Comedy", _source_of(w, OTHER[server]))
    back = _tunarr_down_for_a_moment(w)
    assert _compose(two, seed, server) == [1, 2]
    back()
    assert _nuke(two, two.read("channels.draft.json")["channels"])["returncode"] == 1
    assert w.writes() == [] and _compose(two, seed, server) == [2, 3]


def _llm_run(cli, monkeypatch, server, saves):
    monkeypatch.setattr(cli, "SERVER", server)
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: "prompt.md")
    monkeypatch.setattr("builtins.input", lambda prompt="": saves() if "ready" in prompt else "")
    cli.workflow_ai()


@both_ways
def test_llm_import_stopped_by_a_failed_read_can_be_run_again(two, cli, monkeypatch, server, capsys):
    w = two.use(_world())
    _stranger(w, 1, "Movies", _source_of(w, OTHER[server]))
    back = []

    def saves():
        _put(cli.home, "channels.json", [_ch(1, "Movies")])
        back.append(_tunarr_down_for_a_moment(w))
    with monkeypatch.context() as m:
        m.setattr(cli, "confirm_deploy_scope", lambda *a: pytest.fail("it went on"))
        _llm_run(cli, monkeypatch, server, saves)
    assert [c[0] for c in cli.ran] == ["export.py"]     # stopped there, before any dry run
    assert "Could not read" in capsys.readouterr().out
    back[0]()
    _llm_run(cli, monkeypatch, server, lambda: None)    # the saved file is still there
    assert [(c["number"], c["name"]) for c in w.all_channels()] == [(1, "Movies"), (2, "Movies")]
    assert "t-1" not in _deletes(w)


@both_ways
@pytest.mark.parametrize("workflow", ["ai", "no_ai", "collections"])
def test_a_workflow_still_wipes_the_mixed_channel_it_had_recorded(two, cli, monkeypatch, server, workflow):
    """The new lineup replaced channels.json, but the old record still says it was ours."""
    if workflow == "collections" and server != "plex":
        pytest.skip("collections are Plex channels")
    w = two.use(_world())
    _stranger(w, 95, "Old Mix", _source_of(w, OTHER[server]), _source_of(w, server))
    _put(cli.home, "channels.json", {"channels": [
        _on(server, 95, "Old Mix", {"collection": "Gone Now"} if workflow == "collections" else "X")]})
    if workflow == "ai":
        _llm_run(cli, monkeypatch, server, lambda: _put(
            cli.home, "channels.json", [_ch(1, "A")]))
    elif workflow == "no_ai":
        _no_ai_run(cli, monkeypatch, server)
    else:
        monkeypatch.setattr(cli, "ask", lambda prompt, default="": default)
        cli.workflow_collections()
    assert w.created and "Old Mix" not in _names(w)


# ── A web deploy while the CLI's question waits ────────────────────────────────

@pytest.mark.parametrize("extra", [[], ["--from", "3"]])
@pytest.mark.parametrize("meanwhile", ["nothing", "unrecorded", "recorded", "lineup", "down"])
@both_ways
def test_cli_looks_again_after_the_yes(two, cli, monkeypatch, server, meanwhile, extra, capsys):
    w = two.use(_world())
    _put(cli.home, "channels.json", {"channels": [_on(server, 4, "A")]})

    def answer(prompt, default="n"):
        theirs = _on(OTHER[server], 7, "Web Made")
        if meanwhile in ("unrecorded", "recorded"):
            _stranger(w, 7, "Web Made", _source_of(w, OTHER[server]))
        if meanwhile == "recorded":
            _put(cli.home, "channels.json", {"channels": [_on(server, 4, "A"), theirs]})
        if meanwhile == "lineup":
            _put(cli.home, "channels.json", {"channels": [_on(server, 4, "B")]})
        if meanwhile == "down":
            _tunarr_down_for_a_moment(w)
        return True
    monkeypatch.setattr(cli, "ask_yn", answer)
    deployed = cli.probe_and_deploy(extra_args=extra, server=server)
    out = capsys.readouterr().out
    assert deployed is (meanwhile == "nothing")
    if deployed:
        assert cli.ran[-1][1:1 + len(extra)] == extra and _names(w) == {"A"}
    else:
        assert w.writes() == [] and len(cli.ran) == 1
        assert ("Could not read" if meanwhile == "down" else "nothing was deployed") in out
    assert not (cli.home / cli.CLI_DEPLOY_FILE).exists()


# ── Which reads are made, where and how ────────────────────────────────────────

@both_ways
def test_channels_a_wipe_leaves_alone_are_not_read(two, cli, seed, server):
    w = two.use(_world())
    other = _source_of(w, OTHER[server])
    for n, name in ((5, "Recorded"), (6, "User Kept")):
        _stranger(w, n, name, other)
    record = {"channels": [_on(OTHER[server], 5, "Recorded")]}
    two.write("channels.json", record)
    assert two.pr._unrecorded_elsewhere(server, [6]) == []
    lineup = [_on(server, 1, "A")]
    _draft(two, server, lineup)
    two.drain(asyncio.run(two.pr.run_deploy_selective(two.pr.DeployRequest(
        no_delete=True, selections=[two.pr.DeploySelection(original_number=1, deploy_number=1, include=True)]))))
    assert "A" in _names(w) and _checked(w) == [] and _peeked(w) == []
    two.use(w)
    w.existing_channels = [c for c in w.existing_channels if c["number"] == 5]
    w.created.clear()
    two.write("channels.json", record)
    _compose(two, seed, server)
    _put(cli.home, "channels.json", {"channels": [*record["channels"], _on(server, 1, "A")]})
    _library(cli.home)
    assert cli.keep_args_for(server)[-1] == "5"
    cli.run(["generate_no_ai.py", "--types", "movies", "--min-items", "1", "--server", server])
    assert cli.number_around_unrecorded(server, [], record["channels"])
    if server == "plex":
        cli.run(["generate_from_collections.py", "--apply", "--base", "5", "--min-items", "1"])
    assert _checked(w) == [] and _peeked(w) == []


@both_ways
def test_a_wipe_also_takes_its_own_mixed_channel_that_is_parked(two, cli, server):
    """channels.kept.json is part of the record: a mixed channel of ours there isn't kept."""
    w = two.use(_world())
    _stranger(w, 5, "Parked Mix", _source_of(w, OTHER[server]), _source_of(w, server))
    two.write(SIDECAR, {"channels": [_on(server, 5, "Parked Mix")]})
    assert two.pr._numbers_to_avoid(server, 1) == set()
    _put(cli.home, SIDECAR, two.read(SIDECAR))
    _put(cli.home, "channels.json", {"channels": [_on(server, 5, "A")]})
    assert cli.keep_args_for(server) == []
    _draft(two, server, [_on(server, 5, "A")])
    assert _nuke(two, [_on(server, 5, "A")])["returncode"] == 0
    assert _names(w) == {"A"}


@both_ways
def test_the_web_checks_run_off_the_event_loop(two, monkeypatch, server):
    w = two.use(_world())
    _draft(two, server, [_on(server, 1, "A")])
    main, seen, real = threading.get_ident(), [], channel_engine._read_for_wipe
    monkeypatch.setattr(channel_engine, "_read_for_wipe", lambda *a, **k: (
        seen.append(threading.get_ident()), real(*a, **k))[1])

    async def fake(script, args, tag):
        yield 'data: {"type": "done", "returncode": 0}\n\n'
    monkeypatch.setattr(two.pr, "_locked_stream", fake)
    asyncio.run(two.pr.run_probe(from_channel=None, protected=None))
    asyncio.run(two.pr.validate(file=None, append=True, server=server, content=json.dumps(
        [{"number": 1, "name": "AI", "shuffle": "shuffle", "content": ["A"]}])))
    assert _nuke(two, [_on(server, 1, "A")])["returncode"] == 0 and w.created
    assert len(seen) == 6 and main not in seen


@pytest.fixture
def login(two, cli):
    """A Tunarr with a login, and nothing that has already applied it."""
    from test_plex_snapshots import TUNARR_AUTH, TUNARR_AUTH_CONFIG
    two.config({"jellyfin_url": "http://jf.test:8096", "jellyfin_api_key": "k", **TUNARR_AUTH_CONFIG})
    (cli.home / "config.json").write_bytes((two.data / "config.json").read_bytes())
    channel_engine.set_tunarr_auth()
    w = two.use(_world(tunarr_auth=TUNARR_AUTH))
    _stranger(w, 1, "Theirs", "src-jf")
    _stranger(w, 80, "Theirs Too", "src-jf")
    return w


def test_the_checks_send_the_tunarr_login_web(two, login):
    from routers import status_router
    assert len(two.pr._unrecorded_elsewhere("plex")) == 2
    channel_engine.set_tunarr_auth()
    assert two.pr._numbers_to_avoid("plex", 1) == {1, 80}
    channel_engine.set_tunarr_auth()
    assert status_router.tunarr_source_types() == ["plex", "jellyfin"]


def test_the_checks_send_the_tunarr_login_cli(cli, login):
    assert len(cli.find_unrecorded("plex", [])) == 2


@pytest.mark.parametrize("cmd,first", [
    (["generate_no_ai.py", "--types", "movies", "--min-items", "1"], 2),
    (["generate_from_collections.py", "--apply", "--base", "80", "--min-items", "1"], 81)])
def test_the_checks_send_the_tunarr_login_generators(cli, login, cmd, first):
    _library(cli.home)
    _put(cli.home, "channels.json", {"channels": []})
    assert cli.run(cmd).returncode == 0
    assert min(c["number"] for c in _get(cli.home, "channels.json")["channels"]) == first


def test_source_types_for_the_nuke_card(two):
    from routers import status_router
    w = two.use(_world())
    assert status_router.tunarr_source_types() == ["plex", "jellyfin"]
    w.broken[("GET", "/api/media-sources")] = None
    with pytest.raises(two.pr.HTTPException) as e:
        status_router.tunarr_source_types()
    assert e.value.status_code == 502


@pytest.mark.parametrize("reply", [{"programs": {}}, {"lineup": []}, {"programs": [], "lineup": []},
                                   {"programs": {}, "lineup": {}}, {}])
def test_programming_of_an_unknown_shape_is_an_error(two, reply):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", "src-jf")
    w.programming["t-5"] = reply
    real, w._tunarr = w._tunarr, lambda m, path, b: (
        _json(reply) if path.endswith("/programming") else real(m, path, b))
    with pytest.raises(channel_engine.ChannelEngineError):
        two.pr._unrecorded_elsewhere("plex")


@pytest.mark.parametrize("path", ["/api/media-sources", "/api/channels", "/api/channels/t-5/programming"])
def test_a_reply_that_is_not_what_was_asked_for_is_an_error(two, path):
    w = two.use(_world())
    _stranger(w, 5, "Theirs", "src-jf")
    real = w._tunarr
    w._tunarr = lambda m, p, b: _json("sorry") if p == path else real(m, p, b)
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        two.pr._unrecorded_elsewhere("plex")
    assert "Could not read" in str(e.value)


# ── One folder for both ────────────────────────────────────────────────────────

def test_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("PROGRAMMARR_DATA", raising=False)
    assert programmarr.data_dir() == programmarr.SCRIPT_DIR
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PROGRAMMARR_DATA", "")
    assert programmarr.data_dir() == programmarr.SCRIPT_DIR
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path))
    assert programmarr.data_dir() == str(tmp_path)


@pytest.mark.parametrize("shared", [True, False])
def test_scripts_run_from_the_app_folder_in_the_data_folder(monkeypatch, tmp_path, shared):
    """The real run(): the script is found, and reads and writes the data folder."""
    app_dir, data = tmp_path / "app", tmp_path / "data"
    app_dir.mkdir(), data.mkdir()
    (app_dir / "where.py").write_text("open('here.txt', 'w').close()")
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(app_dir))
    if shared:
        monkeypatch.setenv("PROGRAMMARR_DATA", str(data))
    else:
        monkeypatch.delenv("PROGRAMMARR_DATA", raising=False)
    assert programmarr.run(["where.py"]).returncode == 0
    assert (data / "here.txt").exists() is shared and (app_dir / "here.txt").exists() is not shared


def test_prompt_is_built_from_the_app_folder_into_the_data_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path))
    monkeypatch.setattr(programmarr, "ask_yn", lambda *a, **k: False)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    assert programmarr.generate_prompt() == str(tmp_path / "prompt_for_llm.md")
    assert (tmp_path / "prompt_for_llm.md").exists()


def test_a_data_folder_that_is_not_there_is_an_error(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path / "typo"))
    monkeypatch.setattr(sys, "argv", ["programmarr.py"])
    with pytest.raises(SystemExit) as e:
        programmarr.main()
    assert e.value.code == 1 and "isn't a folder" in capsys.readouterr().out
    assert not os.path.exists(tmp_path / "typo")


@both_ways
def test_cli_and_web_sharing_a_folder_keep_each_others_channels(two, cli, monkeypatch, server):
    """CLI deploy for one server, web Nuke for the other, then the CLI again: recorded all along."""
    monkeypatch.setenv("PROGRAMMARR_DATA", str(two.data))
    other = OTHER[server]
    w = two.use(_world())
    two.write("channels.json", {"channels": [_on(server, 1, "Cli")]})
    assert cli.probe_and_deploy(extra_args=[], server=server)
    lineup = [_on(other, 2, "Web")]
    _draft(two, other, lineup)
    w.requests.clear()
    assert _nuke(two, lineup)["returncode"] == 0
    assert _numbers(_saved(two)) == {"Cli": 1, "Web": 2} == _numbers(w.all_channels())
    record = two.read("channels.json")
    record["channels"][0]["name"] = "Cli 2"
    two.write("channels.json", record)
    assert cli.probe_and_deploy(extra_args=[], server=server,
                                recorded=[_on(server, 1, "Cli"), _on(other, 2, "Web")])
    assert _numbers(w.all_channels()) == {"Cli 2": 1, "Web": 2}
    assert not any(cli.home.glob("channels*.json"))


def test_main_looks_for_config_in_the_data_folder(monkeypatch, tmp_path):
    for name in ("app", "data"):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(tmp_path / "app"))
    monkeypatch.setattr(sys, "argv", ["programmarr.py"])
    monkeypatch.setenv("PROGRAMMARR_DATA", str(tmp_path / "data"))
    did = []
    monkeypatch.setattr(programmarr, "setup_config", lambda: did.append("setup"))
    monkeypatch.setattr(programmarr, "main_menu", lambda: did.append("menu"))
    programmarr.main()
    (tmp_path / "data" / "config.json").write_text("{}")
    programmarr.main()
    assert did == ["setup", "menu", "menu"]
