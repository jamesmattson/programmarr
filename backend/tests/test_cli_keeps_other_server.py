"""test_cli_keeps_other_server.py — the CLI keeps the other server's channels (#36).

The web deploys keep the other server's channels; the CLI must too. A CLI run for one
server never deletes, recreates or drops the other server's channels, in Tunarr or in
channels.json: new channels are numbered around them, "Wipe all" passes their numbers to
create.py's --protect and deploys only this server's channels, and an unreadable
channels.json stops the run before anything changes. A Plex-only run is unchanged (the
CLI Plex snapshots pin that end to end; the Plex-only cases here pin the details).

Also: the editor's library lookup and the recipe preview refuse a server that isn't set
up with the same 400 as the pipeline routes, before any Tunarr read.
"""

import asyncio
import csv
import json
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
from test_channel_server_resolve import BOTH_CFG, JELLY, PLEX, FakeTunarr

PLEX_ONLY_CFG = {k: v for k, v in BOTH_CFG.items() if not k.startswith("jellyfin")}


def _plex(number, name, content=None, **extra):
    return {"number": number, "name": name, "shuffle": "shuffle",
            "content": content if content is not None else [f"{name} title"], **extra}


def _jf(number, name, content=None, **extra):
    return _plex(number, name, content, server="jellyfin", **extra)


def _record(channels):
    return {"channels": channels, "orphaned": [], "suggested_channels": []}


def _write(path, obj):
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


# ── shared helpers (channel_engine) ───────────────────────────────────────────────

def test_read_channel_record(tmp_path):
    assert channel_engine.read_channel_record(str(tmp_path / "none.json")) == []
    p = tmp_path / "channels.json"
    _write(p, _record([_plex(1, "A")]))
    assert channel_engine.read_channel_record(str(p)) == [_plex(1, "A")]
    p.write_text("{oops", encoding="utf-8")
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.read_channel_record(str(p))
    assert "can't be read" in str(e.value)


def test_renumber_clear_of_moves_only_collisions():
    chans = [_plex(1, "A"), _plex(2, "B"), _plex(4, "C")]
    moved = channel_engine.renumber_clear_of(chans, {2, 3})
    assert moved == [(2, 5)]
    assert [c["number"] for c in chans] == [1, 5, 4]
    assert channel_engine.renumber_clear_of(chans, set()) == []


# ── generate_no_ai.py on its own ──────────────────────────────────────────────────

@pytest.fixture
def no_ai(tmp_path, monkeypatch):
    import generate_no_ai
    fields = ["Title", "Year", "Type", "Rating", "Genres", "Director", "Studio", "Actors",
              "Seasons", "Episodes"]
    with open(tmp_path / "plex_library.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for t in ("One", "Two", "Three"):
            w.writerow({"Title": t, "Year": "1995", "Type": "Movie", "Genres": "Comedy"})
            w.writerow({"Title": t + " Fright", "Year": "1985", "Type": "Movie",
                        "Genres": "Horror"})

    def _run(*argv):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["generate_no_ai.py", "--types", "movies",
                                          "--min-items", "1", *argv])
        generate_no_ai.main()
        return tmp_path / "channels.json"
    return _run


def test_no_ai_plex_run_keeps_jellyfin_channels_and_numbers_around_them(no_ai, tmp_path):
    jelly = [_jf(1, "J One"), _jf(3, "J Three")]
    _write(tmp_path / "channels.json", _record(jelly))
    chans = _read(no_ai("--server", "plex"))["channels"]
    assert [c for c in chans if c.get("server")] == jelly
    plex_nums = [c["number"] for c in chans if not c.get("server")]
    assert plex_nums and not set(plex_nums) & {1, 3}
    assert plex_nums[:2] == [2, 4]


def test_no_ai_jellyfin_run_keeps_plex_channels(no_ai, tmp_path):
    plex = [_plex(1, "P One")]
    _write(tmp_path / "channels.json", _record(plex))
    chans = _read(no_ai("--server", "jellyfin"))["channels"]
    assert [c for c in chans if "server" not in c] == plex
    assert all(c["number"] != 1 for c in chans if c.get("server") == "jellyfin")


def test_no_ai_plex_only_output_is_unchanged(no_ai, tmp_path):
    fresh = no_ai().read_bytes()
    _write(tmp_path / "channels.json", _record([_plex(1, "Old"), _plex(9, "Older")]))
    assert no_ai().read_bytes() == fresh


def test_no_ai_refuses_an_unreadable_channels_json(no_ai, tmp_path, capsys):
    (tmp_path / "channels.json").write_text("{oops", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        no_ai()
    assert e.value.code == 1 and "can't be read" in capsys.readouterr().out
    assert (tmp_path / "channels.json").read_text(encoding="utf-8") == "{oops"


# ── generate_from_collections.py ──────────────────────────────────────────────────

@pytest.fixture
def collections(tmp_path, monkeypatch):
    import generate_from_collections as gfc
    monkeypatch.setattr(gfc, "load_config", lambda: {"plex_url": "http://plex.test",
                                                     "plex_token": "tok"})
    monkeypatch.setattr(gfc, "fetch_all_collections", lambda url, tok: [
        {"name": n, "count": 5, "section": "Movies"} for n in ("Alpha", "Beta", "Gamma")])

    def _run(*argv):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setattr(sys, "argv", ["generate_from_collections.py", "--apply", *argv])
        gfc.main()
        return _read(tmp_path / "channels.json")["channels"]
    return _run


def test_collections_never_drop_the_other_servers_channels(collections, tmp_path):
    _write(tmp_path / "channels.json", _record([
        _plex(1, "Low Plex"), _jf(81, "Jelly High"), _plex(82, "Old Collection"),
        _jf(5, "Jelly Low")]))
    chans = collections("--base", "80")
    by_num = {c["number"]: c["name"] for c in chans}
    assert by_num == {1: "Low Plex", 81: "Jelly High", 5: "Jelly Low",
                      80: "Alpha", 82: "Beta", 83: "Gamma"}


def test_collections_plex_only_is_unchanged(collections, tmp_path):
    _write(tmp_path / "channels.json", _record([_plex(1, "Low"), _plex(85, "Old")]))
    chans = collections("--base", "80")
    assert [(c["number"], c["name"]) for c in chans] == [
        (1, "Low"), (80, "Alpha"), (81, "Beta"), (82, "Gamma")]


def test_collections_refuse_an_unreadable_channels_json(collections, tmp_path, capsys):
    (tmp_path / "channels.json").write_text("{oops", encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        collections("--base", "80")
    assert e.value.code == 1 and "can't be read" in capsys.readouterr().out


# ── programmarr.py ────────────────────────────────────────────────────────────────

@pytest.fixture
def cli(tmp_path, monkeypatch):
    """programmarr.py in tmp_path with every script run recorded (returncode 0), and the
    --json file each create.py run was given captured as it was at that moment."""
    import programmarr
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(tmp_path))
    monkeypatch.setattr(programmarr, "SERVER", None)
    runs = []

    class Done:
        returncode = 0

    def fake_run(cmd):
        rec = {"cmd": list(cmd), "json": None}
        if cmd[0] == "create.py":
            name = cmd[cmd.index("--json") + 1] if "--json" in cmd else "channels.json"
            p = tmp_path / name
            rec["json"] = _read(p) if p.exists() else None
        runs.append(rec)
        return Done()

    monkeypatch.setattr(programmarr, "run", fake_run)
    monkeypatch.delenv("PROGRAMMARR_DATA", raising=False)
    monkeypatch.setattr(channel_engine, "api", FakeTunarr([PLEX, JELLY]).api)
    monkeypatch.setattr(programmarr, "ask_yn", lambda prompt, default="n": "Deploy" in prompt)
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    programmarr._runs = runs
    return programmarr


def test_cli_deploy_for_jellyfin_protects_and_skips_plex_channels(cli, tmp_path):
    _write(tmp_path / "channels.json", _record([_plex(1, "P1"), _plex(4, "P4"),
                                                _jf(2, "J2"), _jf(3, "J3")]))
    assert cli.probe_and_deploy(extra_args=[], server="jellyfin")
    probe, deploy = cli._runs
    assert probe["cmd"] == ["create.py", "--probe", "--json", cli.CLI_DEPLOY_FILE,
                            "--protect", "1,4"]
    assert deploy["cmd"] == ["create.py", "--json", cli.CLI_DEPLOY_FILE, "--protect", "1,4"]
    assert [c["name"] for c in deploy["json"]["channels"]] == ["J2", "J3"]
    assert not (tmp_path / cli.CLI_DEPLOY_FILE).exists()
    assert len(_read(tmp_path / "channels.json")["channels"]) == 4


def test_cli_preserve_below_keeps_the_other_server_too(cli, tmp_path):
    _write(tmp_path / "channels.json", _record([_jf(1, "J1"), _plex(20, "P20")]))
    cli.probe_and_deploy(extra_args=["--from", "10"], server="plex")
    assert cli._runs[1]["cmd"] == ["create.py", "--from", "10", "--json", cli.CLI_DEPLOY_FILE,
                                   "--protect", "1"]


@pytest.mark.parametrize("server", [None, "plex"])
def test_cli_plex_only_deploy_args_are_unchanged(cli, tmp_path, server):
    _write(tmp_path / "channels.json", _record([_plex(1, "P1")]))
    assert cli.probe_and_deploy(extra_args=["--from", "5"], server=server)
    assert [r["cmd"] for r in cli._runs] == [["create.py", "--probe", "--from", "5"],
                                             ["create.py", "--from", "5"]]


def test_cli_deploy_stops_on_an_unreadable_channels_json(cli, tmp_path, capsys):
    (tmp_path / "channels.json").write_text("{oops", encoding="utf-8")
    assert cli.probe_and_deploy(extra_args=[], server="plex") is False
    assert cli._runs == [] and "can't be read" in capsys.readouterr().out


def test_confirm_deploy_scope_says_what_is_kept(cli, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "fetch_tunarr_channels",
                        lambda: [{"number": 1}, {"number": 2}])
    _write(tmp_path / "channels.json", _record([_plex(1, "P1")]))
    assert cli.confirm_deploy_scope() == []
    plain = capsys.readouterr().out
    assert cli.confirm_deploy_scope("plex") == []
    assert capsys.readouterr().out == plain          # Plex-only: same prompt as before
    _write(tmp_path / "channels.json", _record([_plex(1, "P1"), _jf(2, "J2")]))
    cli.confirm_deploy_scope("plex")
    assert "your 1 Jellyfin channel(s) are kept" in capsys.readouterr().out


def test_cli_no_ai_workflow_for_jellyfin_never_wipes_plex(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "SERVER", "jellyfin")
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: [{"number": 1}, {"number": 2}])
    _write(tmp_path / "channels.json", _record([_plex(1, "P1"), _jf(2, "J2")]))
    cli.workflow_no_ai()
    creates = [r for r in cli._runs if r["cmd"][0] == "create.py"]
    assert len(creates) == 2
    assert all(r["cmd"][-2:] == ["--protect", "1"] for r in creates)
    assert [c["name"] for c in creates[1]["json"]["channels"]] == ["J2"]
    # Collections are Plex channels: a Jellyfin run doesn't offer them.
    assert not any(r["cmd"][0] == "generate_from_collections.py" for r in cli._runs)


def test_cli_ai_import_restores_kept_channels(cli, tmp_path, monkeypatch):
    """The LLM output is saved over channels.json: the Jellyfin channels come back, an
    LLM channel on a kept number moves, and nothing is doubled."""
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: str(tmp_path / "prompt.md"))
    jelly = [_jf(2, "J2"), _jf(5, "J5")]
    _write(tmp_path / "channels.json", _record([_plex(1, "Old Plex"), *jelly]))

    def llm_saves_output(prompt=""):
        if "channels.json is ready" in prompt:
            lines = [json.dumps({"number": 1, "name": "LLM A", "shuffle": "shuffle",
                                 "content": ["X"]}),
                     json.dumps({"number": 2, "name": "LLM B", "shuffle": "shuffle",
                                 "content": ["Y"]})]
            (tmp_path / "channels.json").write_text("\n".join(lines), encoding="utf-8")
        return ""
    monkeypatch.setattr("builtins.input", llm_saves_output)

    cli.workflow_ai()

    chans = _read(tmp_path / "channels.json")["channels"]
    assert [(c["number"], c["name"]) for c in chans] == [
        (1, "LLM A"), (2, "J2"), (3, "LLM B"), (5, "J5")]
    assert [c for c in chans if c.get("server")] == jelly
    deploy = [r for r in cli._runs if r["cmd"][0] == "create.py"][-1]
    assert deploy["cmd"][-2:] == ["--protect", "2,5"]
    assert [c["name"] for c in deploy["json"]["channels"]] == ["LLM A", "LLM B"]


def test_restore_does_not_double_a_kept_channel_left_in_the_file(cli, tmp_path):
    jelly = [_jf(2, "J2")]
    # The file still holds the old record, its Jellyfin tag stripped by a Plex import.
    _write(tmp_path / "channels.json", _record([_plex(1, "P1"), _plex(2, "J2")]))
    cli.restore_kept_channels(jelly)
    assert _read(tmp_path / "channels.json")["channels"] == [_plex(1, "P1"), _jf(2, "J2")]


def test_cli_runs_stop_before_anything_on_an_unreadable_channels_json(cli, tmp_path):
    (tmp_path / "channels.json").write_text("{oops", encoding="utf-8")
    cli.workflow_no_ai()
    cli.workflow_ai()
    assert cli._runs == []


# ── B: lookup / recipe preview for a server that isn't set up ────────────────────

def test_lookup_for_a_server_not_set_up_is_400_before_tunarr(tmp_path, monkeypatch):
    from routers import channels_router
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(PLEX_ONLY_CFG))
    monkeypatch.setattr(channel_engine, "api",
                        lambda *a, **k: pytest.fail("Tunarr was read"))
    with pytest.raises(HTTPException) as e:
        asyncio.run(channels_router.library_lookup(title="Heat", kind="", refresh=False,
                                                   server="jellyfin"))
    assert e.value.status_code == 400 and "isn't set up" in e.value.detail


def test_recipe_preview_for_a_server_not_set_up_is_400_before_tunarr(tmp_path, monkeypatch):
    from routers import recipes_router
    monkeypatch.setattr(recipes_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(PLEX_ONLY_CFG))
    monkeypatch.setattr(channel_engine, "api",
                        lambda *a, **k: pytest.fail("Tunarr was read"))
    with pytest.raises(HTTPException) as e:
        recipes_router.preview_recipe(recipes_router.PreviewRequest(value="Heat",
                                                                    server="jellyfin"))
    assert e.value.status_code == 400 and "isn't set up" in e.value.detail


# ── leftover LLM output (JSONL / bare array) is readable, not "corrupt" ───────────

def _jsonl(channels):
    return "\n".join(json.dumps(c) for c in channels)


def test_read_channel_record_accepts_every_cli_form_without_rewriting(tmp_path):
    p = tmp_path / "channels.json"
    chans = [_plex(1, "A"), _jf(2, "B")]
    for text in (_jsonl(chans), json.dumps(chans), json.dumps(_record(chans))):
        p.write_text(text, encoding="utf-8")
        assert channel_engine.read_channel_record(str(p)) == chans
        assert p.read_text(encoding="utf-8") == text
    p.write_text(json.dumps(_jf(3, "Lone")), encoding="utf-8")   # one JSONL line
    assert channel_engine.read_channel_record(str(p)) == [_jf(3, "Lone")]
    p.write_text("   \n", encoding="utf-8")
    assert channel_engine.read_channel_record(str(p)) == []
    for garbage in ("{oops", "Sure! Here are your channels:\nnone"):
        p.write_text(garbage, encoding="utf-8")
        with pytest.raises(channel_engine.ChannelEngineError):
            channel_engine.read_channel_record(str(p))


def _ai_run(cli, tmp_path, monkeypatch, leftover_text):
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: str(tmp_path / "prompt.md"))
    (tmp_path / "channels.json").write_text(leftover_text, encoding="utf-8")

    def llm_saves_output(prompt=""):
        if "channels.json is ready" in prompt:
            (tmp_path / "channels.json").write_text(_jsonl([
                {"number": 1, "name": "LLM A", "shuffle": "shuffle", "content": ["X"]},
                {"number": 2, "name": "LLM B", "shuffle": "shuffle", "content": ["Y"]}]),
                encoding="utf-8")
        return ""
    monkeypatch.setattr("builtins.input", llm_saves_output)
    cli.workflow_ai()
    return _read(tmp_path / "channels.json")["channels"]


@pytest.mark.parametrize("form", ["jsonl", "array"])
def test_plex_ai_run_over_leftover_llm_output_proceeds_as_today(cli, tmp_path, monkeypatch, form):
    old = [_plex(1, "Old A"), _plex(7, "Old B")]
    text = _jsonl(old) if form == "jsonl" else json.dumps(old)
    chans = _ai_run(cli, tmp_path, monkeypatch, text)
    assert [(c["number"], c["name"]) for c in chans] == [(1, "LLM A"), (2, "LLM B")]
    creates = [r["cmd"] for r in cli._runs if r["cmd"][0] == "create.py"]
    assert creates == [["create.py", "--probe"], ["create.py"]]


def test_leftover_jsonl_with_jellyfin_channels_is_kept_in_a_plex_run(cli, tmp_path, monkeypatch):
    chans = _ai_run(cli, tmp_path, monkeypatch, _jsonl([_plex(1, "Old"), _jf(5, "J5")]))
    assert [(c["number"], c["name"]) for c in chans] == [(1, "LLM A"), (2, "LLM B"), (5, "J5")]
    assert [r["cmd"] for r in cli._runs if r["cmd"][0] == "create.py"][-1][-2:] == ["--protect", "5"]


def test_garbage_channels_json_still_stops_the_ai_run(cli, tmp_path, monkeypatch):
    (tmp_path / "channels.json").write_text("Sure! Here are your channels:", encoding="utf-8")
    cli.workflow_ai()
    assert cli._runs == []
    assert (tmp_path / "channels.json").read_text(encoding="utf-8") == "Sure! Here are your channels:"


def test_no_ai_over_leftover_jsonl_proceeds(no_ai, tmp_path):
    fresh = no_ai().read_bytes()
    (tmp_path / "channels.json").write_text(_jsonl([_plex(1, "Old")]), encoding="utf-8")
    assert no_ai().read_bytes() == fresh


# ── kept-channels sidecar (an AI import that fails or is aborted keeps them) ───────

def _sidecar(tmp_path):
    return tmp_path / channel_engine.KEPT_SIDECAR


def _ai_run_saving(cli, tmp_path, monkeypatch, start, saved_text=None, interrupt=False):
    """workflow_ai over `start`; at the paste prompt the "LLM output" `saved_text` is
    saved as channels.json, or the user presses Ctrl+C."""
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: str(tmp_path / "prompt.md"))
    _write(tmp_path / "channels.json", _record(start))

    def at_prompt(prompt=""):
        if "channels.json is ready" in prompt:
            if interrupt:
                raise KeyboardInterrupt
            (tmp_path / "channels.json").write_text(saved_text, encoding="utf-8")
        return ""
    monkeypatch.setattr("builtins.input", at_prompt)
    cli.workflow_ai()


def test_failed_ai_import_keeps_the_channels_for_the_next_wipe_all(cli, tmp_path, monkeypatch):
    jelly = [_jf(2, "J2"), _jf(5, "J5")]
    _ai_run_saving(cli, tmp_path, monkeypatch, [_plex(1, "Old"), *jelly],
                   saved_text="Sure! Here are your channels:")
    assert not any(r["cmd"][0] == "create.py" for r in cli._runs)
    assert _read(_sidecar(tmp_path))["channels"] == jelly
    # The user fixes channels.json by hand (Plex channels only) and deploys "Wipe all".
    _write(tmp_path / "channels.json", _record([_plex(1, "Fixed")]))
    cli._runs.clear()
    assert cli.probe_and_deploy(extra_args=[], server="plex")
    assert cli._runs[1]["cmd"] == ["create.py", "--json", cli.CLI_DEPLOY_FILE,
                                   "--protect", "2,5"]
    assert [c["name"] for c in cli._runs[1]["json"]["channels"]] == ["Fixed"]


def test_ctrl_c_at_the_paste_prompt_leaves_the_sidecar(cli, tmp_path, monkeypatch):
    jelly = [_jf(2, "J2")]
    with pytest.raises(KeyboardInterrupt):
        _ai_run_saving(cli, tmp_path, monkeypatch, [_plex(1, "Old"), *jelly], interrupt=True)
    assert _read(_sidecar(tmp_path))["channels"] == jelly


def test_successful_ai_import_deletes_the_sidecar(cli, tmp_path, monkeypatch):
    jelly = [_jf(2, "J2")]
    _ai_run_saving(cli, tmp_path, monkeypatch, [_plex(1, "Old"), *jelly],
                   saved_text=_jsonl([_plex(1, "LLM A"), _plex(3, "LLM B")]))
    assert not _sidecar(tmp_path).exists()
    chans = _read(tmp_path / "channels.json")["channels"]
    assert [(c["number"], c["name"]) for c in chans] == [(1, "LLM A"), (2, "J2"), (3, "LLM B")]


def test_a_second_ai_run_after_a_failed_one_still_restores(cli, tmp_path, monkeypatch):
    jelly = [_jf(2, "J2")]
    _ai_run_saving(cli, tmp_path, monkeypatch, [_plex(1, "Old"), *jelly],
                   saved_text="Sure! Here are your channels:")
    # channels.json is now the bad LLM output; the user starts over with a fresh file.
    monkeypatch.setattr("builtins.input", lambda prompt="": "")
    (tmp_path / "channels.json").unlink()
    _ai_run_saving(cli, tmp_path, monkeypatch, [],
                   saved_text=_jsonl([_plex(1, "LLM A"), _plex(2, "LLM B")]))
    chans = _read(tmp_path / "channels.json")["channels"]
    assert [(c["number"], c["name"]) for c in chans] == [(1, "LLM A"), (2, "J2"), (3, "LLM B")]
    assert not _sidecar(tmp_path).exists()


def test_plex_only_ai_run_never_writes_a_sidecar(cli, tmp_path, monkeypatch):
    with pytest.raises(KeyboardInterrupt):
        _ai_run_saving(cli, tmp_path, monkeypatch, [_plex(1, "Old")], interrupt=True)
    assert not _sidecar(tmp_path).exists()


def test_no_ai_merges_and_then_clears_the_sidecar(no_ai, tmp_path):
    _write(tmp_path / "channels.json", _record([_plex(1, "Leftover")]))
    jelly = [_jf(1, "J1"), _jf(3, "J3")]
    _write(_sidecar(tmp_path), _record(jelly))
    chans = _read(no_ai())["channels"]
    assert [c for c in chans if c.get("server")] == jelly
    assert not {1, 3} & {c["number"] for c in chans if not c.get("server")}
    assert not _sidecar(tmp_path).exists()


def test_no_ai_record_wins_over_the_sidecar_on_a_number(no_ai, tmp_path):
    _write(tmp_path / "channels.json", _record([_jf(1, "J1 now")]))
    _write(_sidecar(tmp_path), _record([_jf(1, "J1 old"), _jf(4, "J4")]))
    chans = _read(no_ai())["channels"]
    assert sorted((c["number"], c["name"]) for c in chans if c.get("server")) == [
        (1, "J1 now"), (4, "J4")]
    assert not _sidecar(tmp_path).exists()


def test_collections_merge_and_then_clear_the_sidecar(collections, tmp_path):
    _write(tmp_path / "channels.json", _record([_plex(1, "Low Plex")]))
    _write(_sidecar(tmp_path), _record([_jf(80, "Jelly 80")]))
    chans = collections("--base", "80")
    assert {c["number"]: c["name"] for c in chans} == {
        1: "Low Plex", 80: "Jelly 80", 81: "Alpha", 82: "Beta", 83: "Gamma"}
    assert not _sidecar(tmp_path).exists()


def test_unreadable_sidecar_stops_the_run(cli, tmp_path, capsys):
    _write(tmp_path / "channels.json", _record([_plex(1, "P1")]))
    _sidecar(tmp_path).write_text("{oops", encoding="utf-8")
    assert cli.probe_and_deploy(extra_args=[], server="plex") is False
    assert cli._runs == [] and "can't be read" in capsys.readouterr().out


# ── clash check: this run's channel on a number kept for the other server ─────────

def test_cli_deploy_stops_when_a_channel_sits_on_a_kept_number(cli, tmp_path, capsys):
    _write(tmp_path / "channels.json", _record([_plex(1, "P1"), _plex(2, "Clashing"),
                                                _jf(2, "J2")]))
    assert cli.probe_and_deploy(extra_args=[], server="plex") is False
    assert cli._runs == []
    out = capsys.readouterr().out
    assert "#2 Clashing" in out and "Jellyfin" in out


def test_clash_check_sees_sidecar_numbers_too(cli, tmp_path, capsys):
    _write(tmp_path / "channels.json", _record([_plex(4, "On Four")]))
    _write(_sidecar(tmp_path), _record([_jf(4, "J4")]))
    assert cli.probe_and_deploy(extra_args=[], server="plex") is False
    assert cli._runs == [] and "#4 On Four" in capsys.readouterr().out


def test_aborted_runs_for_both_servers_never_lose_parked_channels(cli, tmp_path, monkeypatch):
    """Plex paste saved then Ctrl+C (Jellyfin parked), then a Jellyfin paste aborted:
    the second park merges into the sidecar, so a Plex "Wipe all" still keeps J2."""
    monkeypatch.setattr(cli, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(cli, "generate_prompt", lambda: str(tmp_path / "prompt.md"))
    _write(tmp_path / "channels.json", _record([_plex(1, "Old"), _jf(2, "J2")]))

    def save_then_abort(prompt=""):
        if "channels.json is ready" in prompt:
            (tmp_path / "channels.json").write_text(_jsonl([_plex(1, "LLM A")]),
                                                    encoding="utf-8")
            raise KeyboardInterrupt
        return ""
    monkeypatch.setattr("builtins.input", save_then_abort)
    with pytest.raises(KeyboardInterrupt):
        cli.workflow_ai()
    assert _read(_sidecar(tmp_path))["channels"] == [_jf(2, "J2")]

    def abort(prompt=""):
        if "channels.json is ready" in prompt:
            raise KeyboardInterrupt
        return ""
    monkeypatch.setattr("builtins.input", abort)
    monkeypatch.setattr(cli, "SERVER", "jellyfin")
    with pytest.raises(KeyboardInterrupt):
        cli.workflow_ai()
    assert _read(_sidecar(tmp_path))["channels"] == [_plex(1, "LLM A"), _jf(2, "J2")]

    monkeypatch.setattr(cli, "SERVER", "plex")
    cli._runs.clear()
    assert cli.probe_and_deploy(extra_args=[], server="plex")
    assert cli._runs[1]["cmd"][-2:] == ["--protect", "2"]


def test_own_parked_channels_are_superseded_only_by_a_full_rebuild(tmp_path):
    rec = str(tmp_path / "channels.json")
    parked = [_plex(7, "Parked Plex"), _jf(2, "J2")]
    channel_engine.write_kept_sidecar(rec, parked)
    # A partial Plex write (collections) that took #7 for something else: still parked.
    channel_engine.settle_kept_sidecar(rec, [_plex(7, "Alpha")], "plex", rebuilt=False)
    assert channel_engine.read_kept_sidecar(rec) == parked
    # The parked Plex channel itself written back: settled.
    channel_engine.settle_kept_sidecar(rec, [_plex(7, "Parked Plex")], "plex", rebuilt=False)
    assert channel_engine.read_kept_sidecar(rec) == [_jf(2, "J2")]
    # A full Jellyfin rebuild supersedes Jellyfin's own parked channels.
    channel_engine.settle_kept_sidecar(rec, [_jf(1, "New")], "jellyfin")
    assert not _sidecar(tmp_path).exists()


def test_merge_parked_keeps_everything_and_dedupes_by_number_and_server():
    old = [_jf(2, "J2 old"), _plex(1, "P1"), _jf(5, "J5")]
    assert channel_engine.merge_parked(old, [_jf(2, "J2 new"), _plex(3, "P3")]) == [
        _plex(1, "P1"), _jf(2, "J2 new"), _plex(3, "P3"), _jf(5, "J5")]


def _settle_fails(monkeypatch, exc):
    def boom(*a, **k):
        raise exc
    monkeypatch.setattr(channel_engine, "settle_kept_sidecar", boom)


@pytest.mark.parametrize("exc", [OSError("locked"),
                                 channel_engine.ChannelEngineError("can't be read")])
def test_restore_warns_and_carries_on_when_settling_fails(cli, tmp_path, monkeypatch,
                                                         capsys, exc):
    _write(tmp_path / "channels.json", _record([_plex(1, "P1")]))
    _settle_fails(monkeypatch, exc)
    cli.restore_kept_channels([_jf(2, "J2")])
    assert _read(tmp_path / "channels.json")["channels"] == [_plex(1, "P1"), _jf(2, "J2")]
    assert channel_engine.KEPT_SIDECAR in capsys.readouterr().out


@pytest.mark.parametrize("exc", [OSError("locked"),
                                 channel_engine.ChannelEngineError("can't be read")])
def test_no_ai_warns_and_exits_zero_when_settling_fails(no_ai, tmp_path, monkeypatch,
                                                       capsys, exc):
    _settle_fails(monkeypatch, exc)
    out = no_ai()                       # no SystemExit: the run succeeds
    assert _read(out)["channels"]
    assert "WARNING" in capsys.readouterr().out


def test_collections_warn_and_carry_on_when_settling_fails(collections, tmp_path, monkeypatch,
                                                           capsys):
    _write(tmp_path / "channels.json", _record([_plex(1, "Low")]))
    _settle_fails(monkeypatch, OSError("locked"))
    assert collections("--base", "80")
    assert "WARNING" in capsys.readouterr().out
