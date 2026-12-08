"""test_channel_server_tags.py — which server a run is for, and every writer tagging
Jellyfin channels (#36, PR 2).

A channel with "server": "jellyfin" plays from Jellyfin; a channel with no `server` is
Plex, always. So every writer that builds channels for a Jellyfin run tags them, and a
Plex run writes exactly what it always did (no tag anywhere, no new keys).
"""

import asyncio
import csv
import json
import sys

import pytest
from fastapi import HTTPException

import channel_engine
from conftest import movie, show

PLEX_CFG = {"plex_url": "http://plex:32400", "plex_token": "tok"}
JELLY_CFG = {"jellyfin_url": "http://jf:8096", "jellyfin_api_key": "key"}
BOTH_CFG = {**PLEX_CFG, **JELLY_CFG}


def _write_json(path, obj):
    path.write_text(json.dumps(obj, indent=2), encoding="utf-8")


def _read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _no_server_anywhere(path):
    return '"server"' not in path.read_text(encoding="utf-8")


# ── run_server: which server one run is for ─────────────────────────────────────

@pytest.mark.parametrize("cfg, expected", [
    ({}, "plex"),                       # nothing set up: Plex, as always
    (PLEX_CFG, "plex"),
    ({"plex_servers": [{"url": "http://p", "token": "t"}]}, "plex"),
    (JELLY_CFG, "jellyfin"),            # Jellyfin is the only server set up
    (BOTH_CFG, "plex"),                 # both set up, nothing asked: Plex
    ({**PLEX_CFG, "jellyfin_url": "http://jf:8096"}, "plex"),  # half a Jellyfin setup
], ids=["none", "plex", "plex-servers", "jellyfin-only", "both", "jellyfin-half"])
def test_run_server_default(cfg, expected):
    assert channel_engine.run_server(cfg) == expected
    assert channel_engine.run_server(cfg, "") == expected
    assert channel_engine.run_server(cfg, None) == expected


@pytest.mark.parametrize("cfg, requested, expected", [
    (BOTH_CFG, "jellyfin", "jellyfin"),
    (BOTH_CFG, "plex", "plex"),
    (BOTH_CFG, "Jellyfin", "jellyfin"),
    (JELLY_CFG, "jellyfin", "jellyfin"),
    (PLEX_CFG, "plex", "plex"),
])
def test_run_server_request_wins_when_set_up(cfg, requested, expected):
    assert channel_engine.run_server(cfg, requested) == expected


@pytest.mark.parametrize("cfg, requested, says", [
    (PLEX_CFG, "jellyfin", "jellyfin_url and jellyfin_api_key"),
    (JELLY_CFG, "plex", "plex_url and plex_token"),
    ({}, "jellyfin", "isn't set up"),
    (BOTH_CFG, "emby", "Unknown media server"),
])
def test_run_server_refuses_a_server_not_set_up(cfg, requested, says):
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.run_server(cfg, requested)
    assert says in str(e.value)


def test_tag_channels_plex_changes_nothing():
    chans = [{"number": 1, "name": "A"}, {"number": 2, "name": "B"}]
    before = json.dumps(chans)
    assert channel_engine.tag_channels(chans, "plex") is False
    assert json.dumps(chans) == before


def test_tag_channels_jellyfin_and_stray_tags():
    chans = [{"number": 1}, {"number": 2, "server": "plex"}]
    assert channel_engine.tag_channels(chans, "jellyfin") is True
    assert all(c["server"] == "jellyfin" for c in chans)
    assert channel_engine.tag_channels(chans, "plex") is True
    assert all("server" not in c for c in chans)


def test_channel_server_tag():
    assert channel_engine.channel_server_tag(None) is None
    assert channel_engine.channel_server_tag("plex") is None
    assert channel_engine.channel_server_tag("jellyfin") == "jellyfin"
    with pytest.raises(ValueError):
        channel_engine.channel_server_tag("emby")


def test_export_server(tmp_path):
    assert channel_engine.export_server(tmp_path) is None
    _write_json(tmp_path / "export_summary.json", {"movies": 1})
    assert channel_engine.export_server(tmp_path) == "plex"
    _write_json(tmp_path / "export_summary.json", {"movies": 1, "server": "jellyfin"})
    assert channel_engine.export_server(tmp_path) == "jellyfin"
    (tmp_path / "export_summary.json").write_text("{not json", encoding="utf-8")
    assert channel_engine.export_server(tmp_path) is None


# ── export.py ──────────────────────────────────────────────────────────────────

def _ident(**kw):
    return [{"type": k, "id": v} for k, v in kw.items()]


def _tmovie(title, tid, year=2000, genres=()):
    return {"id": tid, "program": {"title": title, "year": year, "rating": "R",
                                   "genres": [{"name": g} for g in genres],
                                   "directors": [{"name": "Some Director"}],
                                   "studios": [{"name": "Some Studio"}],
                                   "actors": [{"name": "A"}, {"name": "B"}],
                                   "mediaSourceId": "jfsrc", "identifiers": _ident(jellyfin=tid)}}


def _tepisode(show_title, n, season=1):
    return {"id": f"{show_title}-{n}", "program": {
        "title": f"{show_title} E{n}", "rating": "TV-PG", "season": {"index": season},
        "show": {"uuid": show_title, "title": show_title, "year": 1993,
                 "genres": [{"name": "Comedy"}], "studios": [{"name": "NBC"}]}}}


def _src(kind, name, libs):
    return {"type": kind, "name": name, "libraries": [
        {"id": lid, "name": lid, "mediaType": mt, "enabled": True} for lid, mt in libs]}


PLEX_SRC = _src("plex", "My Plex", [("pm", "movies"), ("pt", "shows")])
JELLY_SRC = _src("jellyfin", "My Jellyfin", [("jm", "movies"), ("jt", "shows")])
LIBS = {
    "pm": [_tmovie("Plex Only Movie", "p1")],
    "pt": [_tepisode("Plex Only Show", 1)],
    "jm": [_tmovie("Heat", "j1", 1995, ["Crime", "Action"]), _tmovie("Alien", "j2", 1979)],
    "jt": [_tepisode("Frasier", 1), _tepisode("Frasier", 2), _tepisode("Frasier", 3, season=2)],
}


@pytest.fixture
def fake_tunarr(monkeypatch):
    """Serve `sources` through channel_engine.api; returns the libraries read."""
    def _serve(sources):
        read = []

        def fake_api(url, method, path, body=None, timeout=60):
            if path == "/api/media-sources":
                return sources
            if "/media-libraries/" in path:
                lid = path.split("/media-libraries/")[1].split("/")[0]
                read.append(lid)
                return LIBS[lid]
            return None
        monkeypatch.setattr(channel_engine, "api", fake_api)
        return read
    return _serve


@pytest.fixture
def run_export(tmp_path, monkeypatch):
    import export

    def _run(cfg, argv=()):
        monkeypatch.chdir(tmp_path)
        _write_json(tmp_path / "config.json", {"tunarr_url": "http://tunarr:8000", **cfg})
        monkeypatch.setattr(sys, "argv", ["export.py", *argv])
        monkeypatch.setattr(channel_engine, "_TUNARR_AUTH", None)  # restored after the test
        export.main()
        return tmp_path
    return _run


def _csv_rows(path):
    with open(path, encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


@pytest.mark.parametrize("cfg, argv", [
    (JELLY_CFG, []),                         # Jellyfin only: the default, no Plex needed
    (BOTH_CFG, ["--server", "jellyfin"]),    # both set up: asked for explicitly
], ids=["jellyfin-only-default", "both-requested"])
def test_jellyfin_export_reads_only_jellyfin_from_tunarr(run_export, fake_tunarr, cfg, argv):
    read = fake_tunarr([PLEX_SRC, JELLY_SRC])
    out = run_export(cfg, argv)
    assert set(read) == {"jm", "jt"}  # Plex libraries never read
    rows = {r["Title"]: r for r in _csv_rows(out / "plex_library.csv")}
    assert set(rows) == {"Heat", "Alien", "Frasier"}
    heat, frasier = rows["Heat"], rows["Frasier"]
    assert (heat["Type"], heat["Year"], heat["Genres"], heat["Director"], heat["Studio"]) == \
        ("Movie", "1995", "Crime|Action", "Some Director", "Some Studio")
    assert (frasier["Type"], frasier["Episodes"], frasier["Seasons"], frasier["Studio"]) == \
        ("TV", "3", "2", "NBC")
    for r in rows.values():
        assert r["Country"] == r["Mood"] == r["Style"] == ""
        assert r["Source"] == ""  # one Jellyfin source, like one Plex server
    assert _read_json(out / "export_summary.json") == {
        "movies": 2, "tv_shows": 1, "skipped_movies": 0, "skipped_shows": 0,
        "server": "jellyfin"}


def test_jellyfin_export_without_a_jellyfin_source_says_add_it(run_export, fake_tunarr, capsys):
    fake_tunarr([PLEX_SRC])
    with pytest.raises(SystemExit) as e:
        run_export(JELLY_CFG)
    assert e.value.code == 1
    assert "Tunarr has no Jellyfin media source" in capsys.readouterr().out


def test_export_request_for_a_server_not_set_up_fails(run_export, fake_tunarr, capsys):
    fake_tunarr([JELLY_SRC])
    with pytest.raises(SystemExit) as e:
        run_export(PLEX_CFG, ["--server", "jellyfin"])
    assert e.value.code == 1
    assert "Jellyfin isn't set up" in capsys.readouterr().out


def test_plex_export_unchanged_when_jellyfin_is_also_set_up(run, tmp_path):
    """Setting up Jellyfin too changes nothing about a Plex export — same CSV bytes,
    same summary, and no `server` key."""
    import export
    import plex_world
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    run(export, [], plex_world.World(), cwd=a)
    run(export, [], plex_world.World(), cwd=b, config=JELLY_CFG)
    assert (a / "plex_library.csv").read_bytes() == (b / "plex_library.csv").read_bytes()
    assert (a / "export_summary.json").read_bytes() == (b / "export_summary.json").read_bytes()
    assert set(_read_json(b / "export_summary.json")) == {
        "movies", "tv_shows", "skipped_movies", "skipped_shows"}


def test_export_route_passes_server_through(pr, monkeypatch):
    seen = []

    def fake_stream(script, args, tag):
        seen.append(args)

        async def _gen():
            yield "data: {}\n\n"
        return _gen()
    monkeypatch.setattr(pr, "_stream", fake_stream)

    asyncio.run(pr.run_export(pr.ExportOptions()))
    assert seen[-1] == []  # nothing asked: exactly today's arguments

    with pytest.raises(HTTPException) as e:   # not set up
        asyncio.run(pr.run_export(pr.ExportOptions(server="jellyfin")))
    assert e.value.status_code == 400

    _write_json(pr._test_data_dir / "config.json", BOTH_CFG)
    asyncio.run(pr.run_export(pr.ExportOptions(server="jellyfin")))
    assert seen[-1] == ["--server", "jellyfin"]

    with pytest.raises(HTTPException):
        asyncio.run(pr.run_export(pr.ExportOptions(server="emby")))


# ── compose ────────────────────────────────────────────────────────────────────

LIBRARY = [movie("Funny One", genres="Comedy"), movie("Funny Two", genres="Comedy"),
           show("Big Show", genres="Comedy", episodes=200)]
SPECS = [{"kind": "genre", "genre": "Comedy"}, {"kind": "marathon", "value": "Big Show"}]


def _compose(pr, server=None):
    req = pr.ComposeRequest(specs=[pr.CandidateSpec(**s) for s in SPECS], server=server)
    return pr.compose_channels(req)


def _draft(pr):
    return _read_json(pr._test_data_dir / "channels.draft.json")


def test_compose_plex_draft_has_no_tags(pr, seed):
    seed(LIBRARY)
    _write_json(pr._test_data_dir / "config.json", BOTH_CFG)  # Jellyfin set up too
    _compose(pr)
    assert _no_server_anywhere(pr._test_data_dir / "channels.draft.json")
    assert set(_draft(pr)) == {"channels", "orphaned", "suggested_channels"}


def test_compose_follows_a_jellyfin_export(pr, seed):
    seed(LIBRARY)
    _write_json(pr._test_data_dir / "config.json", BOTH_CFG)
    _write_json(pr._test_data_dir / "export_summary.json", {"movies": 2, "server": "jellyfin"})
    _compose(pr)
    draft = _draft(pr)
    assert draft["server"] == "jellyfin"
    assert len(draft["channels"]) == 2
    assert all(c["server"] == "jellyfin" for c in draft["channels"])


def test_compose_jellyfin_only_setup_defaults_to_jellyfin(pr, seed):
    seed(LIBRARY)
    _write_json(pr._test_data_dir / "config.json", JELLY_CFG)
    _compose(pr)
    assert all(c["server"] == "jellyfin" for c in _draft(pr)["channels"])


def test_compose_request(pr, seed):
    seed(LIBRARY)
    with pytest.raises(HTTPException) as e:  # Jellyfin isn't set up
        _compose(pr, "jellyfin")
    assert e.value.status_code == 400
    _write_json(pr._test_data_dir / "config.json", BOTH_CFG)
    _compose(pr, "jellyfin")
    assert _draft(pr)["server"] == "jellyfin"
    _compose(pr, "plex")
    assert _no_server_anywhere(pr._test_data_dir / "channels.draft.json")
    # A request contradicting the export would tag Plex titles as Jellyfin ones.
    _write_json(pr._test_data_dir / "export_summary.json", {"movies": 2})
    with pytest.raises(HTTPException) as e:
        _compose(pr, "jellyfin")
    assert "exported from Plex" in e.value.detail


# ── validate (AI extras) ───────────────────────────────────────────────────────

AI = '{"number": 10, "name": "Heist Films", "shuffle": "shuffle", "content": ["B"]}'


def _validate(pr, content=AI, append=True, server=None):
    return asyncio.run(pr.validate(file=None, content=content, append=append, server=server))


def test_ai_extras_follow_a_jellyfin_draft(pr):
    _write_json(pr._test_data_dir / "channels.draft.json", {
        "server": "jellyfin", "orphaned": [], "suggested_channels": [],
        "channels": [{"number": 1, "name": "Comedy", "content": ["A"], "server": "jellyfin"}]})
    _validate(pr)
    draft = _draft(pr)
    assert draft["server"] == "jellyfin"
    assert [c.get("server") for c in draft["channels"]] == ["jellyfin", "jellyfin"]


def test_ai_extras_on_a_plex_draft_stay_untagged(pr):
    _write_json(pr._test_data_dir / "export_summary.json", {"server": "jellyfin"})
    _write_json(pr._test_data_dir / "channels.draft.json", {
        "orphaned": [], "suggested_channels": [],
        "channels": [{"number": 1, "name": "Comedy", "content": ["A"]}]})
    _validate(pr)  # the draft decides, not the export
    assert _no_server_anywhere(pr._test_data_dir / "channels.draft.json")
    with pytest.raises(HTTPException):  # asking for the other server is refused
        _write_json(pr._test_data_dir / "config.json", BOTH_CFG)
        _validate(pr, server="jellyfin")


def test_ai_extras_without_a_draft_follow_the_export(pr):
    _write_json(pr._test_data_dir / "config.json", JELLY_CFG)
    _write_json(pr._test_data_dir / "export_summary.json", {"server": "jellyfin"})
    _validate(pr)
    draft = _draft(pr)
    assert draft["server"] == "jellyfin" and draft["channels"][0]["server"] == "jellyfin"


def test_fresh_validate_tags_for_jellyfin_and_strips_for_plex(pr):
    _write_json(pr._test_data_dir / "config.json", JELLY_CFG)
    _write_json(pr._test_data_dir / "export_summary.json", {"server": "jellyfin"})
    _validate(pr, append=False)
    draft = _draft(pr)
    assert draft["server"] == "jellyfin" and draft["channels"][0]["server"] == "jellyfin"

    # A Plex run: whatever `server` the LLM wrote is dropped — no tag means Plex.
    (pr._test_data_dir / "export_summary.json").unlink()
    _write_json(pr._test_data_dir / "config.json", PLEX_CFG)
    stray = '{"number": 10, "name": "X", "content": ["B"], "server": "jellyfin"}'
    _validate(pr, content=stray, append=False)
    assert _no_server_anywhere(pr._test_data_dir / "channels.draft.json")


# ── collections stay Plex ──────────────────────────────────────────────────────

def test_collection_channel_in_a_jellyfin_draft_stays_plex(pr):
    _write_json(pr._test_data_dir / "channels.draft.json", {
        "server": "jellyfin", "orphaned": [], "suggested_channels": [],
        "channels": [{"number": 1, "name": "Comedy", "content": ["A"], "server": "jellyfin"}]})
    pr.apply_collections([pr.CollectionSelection(name="Kometa Picks", channel_number=80,
                                                 include=True)])
    draft = _draft(pr)
    assert draft["server"] == "jellyfin"
    assert draft["channels"][0]["server"] == "jellyfin"
    assert "server" not in draft["channels"][1]  # a Plex collection: an untagged Plex channel


# ── generate_no_ai.py ──────────────────────────────────────────────────────────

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

    def _run(*argv, summary=None):
        monkeypatch.chdir(tmp_path)
        if summary is not None:
            _write_json(tmp_path / "export_summary.json", summary)
        monkeypatch.setattr(sys, "argv", ["generate_no_ai.py", "--types", "movies",
                                          "--min-items", "1", *argv])
        generate_no_ai.main()
        return tmp_path / "channels.json"
    return _run


def test_no_ai_plex_is_untagged(no_ai):
    assert _no_server_anywhere(no_ai())
    assert _no_server_anywhere(no_ai(summary={"movies": 3}))


def test_no_ai_follows_a_jellyfin_export(no_ai):
    chans = _read_json(no_ai(summary={"movies": 3, "server": "jellyfin"}))["channels"]
    assert chans and all(c["server"] == "jellyfin" for c in chans)


def test_no_ai_server_flag(no_ai, tmp_path):
    assert _no_server_anywhere(no_ai("--server", "plex"))          # no export summary
    # A Jellyfin run keeps Plex channels already in the file (test_cli_keeps_other_server);
    # start from no file so every channel here is this run's.
    (tmp_path / "channels.json").unlink()
    chans = _read_json(no_ai("--server", "jellyfin"))["channels"]
    assert all(c["server"] == "jellyfin" for c in chans)
    chans = _read_json(no_ai("--server", "jellyfin", summary={"server": "jellyfin"}))["channels"]
    assert all(c["server"] == "jellyfin" for c in chans)


@pytest.mark.parametrize("flag, summary, exported", [
    ("jellyfin", {"movies": 3}, "Plex"),
    ("plex", {"movies": 3, "server": "jellyfin"}, "Jellyfin"),
], ids=["plex-export-jellyfin-flag", "jellyfin-export-plex-flag"])
def test_no_ai_server_flag_must_match_the_export(no_ai, capsys, flag, summary, exported):
    with pytest.raises(SystemExit) as e:
        no_ai("--server", flag, summary=summary)
    assert e.value.code == 1
    assert f"exported from {exported}" in capsys.readouterr().out


# ── programmarr.py LLM import ──────────────────────────────────────────────────

@pytest.fixture
def cli(tmp_path, monkeypatch):
    import programmarr
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(tmp_path))
    monkeypatch.setattr(programmarr, "SERVER", None)
    return programmarr


def test_llm_import_plex_dict_is_left_alone(cli, tmp_path):
    path = tmp_path / "channels.json"
    raw = json.dumps({"channels": [{"number": 1, "name": "A", "content": ["X"]}]})
    path.write_text(raw, encoding="utf-8")
    assert cli.validate_and_fix_channels_json(str(path))
    assert path.read_text(encoding="utf-8") == raw  # not even rewritten


@pytest.mark.parametrize("raw", [
    '{"number": 1, "name": "A", "content": ["X"]}\n{"number": 2, "name": "B", "content": ["Y"]}',
    '[{"number": 1, "name": "A", "content": ["X"]}]',
    '{"channels": [{"number": 1, "name": "A", "content": ["X"]}]}',
], ids=["jsonl", "array", "dict"])
def test_llm_import_tags_a_jellyfin_run(cli, tmp_path, raw):
    _write_json(tmp_path / "export_summary.json", {"server": "jellyfin"})
    path = tmp_path / "channels.json"
    path.write_text(raw, encoding="utf-8")
    assert cli.validate_and_fix_channels_json(str(path))
    assert all(c["server"] == "jellyfin" for c in _read_json(path)["channels"])


def test_llm_import_server_flag_wins(cli, tmp_path, monkeypatch):
    _write_json(tmp_path / "export_summary.json", {"server": "jellyfin"})
    monkeypatch.setattr(cli, "SERVER", "plex")
    path = tmp_path / "channels.json"
    path.write_text('[{"number": 1, "name": "A", "content": ["X"]}]', encoding="utf-8")
    assert cli.validate_and_fix_channels_json(str(path))
    assert _no_server_anywhere(path)


# ── Channels editor / raw write ────────────────────────────────────────────────

@pytest.fixture
def chans(tmp_path, monkeypatch):
    from routers import channels_router
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    _write_json(tmp_path / "channels.json", {"orphaned": [], "suggested_channels": [], "channels": [
        {"number": 1, "name": "Plex One", "shuffle": "shuffle", "content": ["A"]},
        {"number": 2, "name": "Jelly Two", "shuffle": "shuffle", "content": ["B"],
         "server": "jellyfin"},
    ]})
    channels_router._test_path = tmp_path / "channels.json"
    return channels_router


def _saved(cr, number):
    return next(c for c in _read_json(cr._test_path)["channels"] if c["number"] == number)


def _editor_payload(number, name):
    # What Channels.tsx sends: it never carries `server` (or `icon`).
    return {"number": number, "name": name, "shuffle": "ordered", "content": ["Z"]}


def test_editor_save_keeps_a_jellyfin_tag(chans):
    chans.update_channel(2, _editor_payload(2, "Jelly Two"))
    saved = _saved(chans, 2)
    assert saved["server"] == "jellyfin" and saved["content"] == ["Z"]


def test_editor_save_never_tags_a_plex_channel(chans):
    chans.update_channel(1, _editor_payload(1, "Plex One"))
    assert "server" not in _saved(chans, 1)
    chans.update_channel(1, {**_editor_payload(1, "Plex One"), "server": "plex"})
    assert "server" not in _saved(chans, 1)  # "plex" is stored as no tag


@pytest.mark.parametrize("number, server", [(1, "jellyfin"), (2, "plex"), (1, "emby")])
def test_editor_save_refuses_changing_or_unknown_server(chans, number, server):
    before = chans._test_path.read_bytes()
    with pytest.raises(HTTPException) as e:
        chans.update_channel(number, {**_editor_payload(number, "X"), "server": server})
    assert e.value.status_code == 400
    assert chans._test_path.read_bytes() == before


def test_raw_write_keeps_tags_and_validates(chans):
    data = _read_json(chans._test_path)
    data["channels"].append({"number": 3, "name": "C", "content": [], "server": "plex"})
    chans.replace_channels(data)
    saved = _read_json(chans._test_path)["channels"]
    assert [c.get("server") for c in saved] == [None, "jellyfin", None]
    assert "server" not in saved[2]

    before = chans._test_path.read_bytes()
    data["channels"].append({"number": 4, "name": "D", "content": [], "server": "emby"})
    with pytest.raises(HTTPException) as e:
        chans.replace_channels(data)
    assert e.value.status_code == 400
    assert chans._test_path.read_bytes() == before


# ── review follow-ups ──────────────────────────────────────────────────────────

TOKENLESS_PLEX = {"plex_servers": [{"url": "http://p", "token": ""}]}  # a LAN Plex, as Settings saves it


def test_tokenless_plex_counts_as_set_up():
    cfg = {**TOKENLESS_PLEX, **JELLY_CFG}
    assert channel_engine.run_server(cfg) == "plex"          # both set up: Plex
    assert channel_engine.run_server(cfg, "plex") == "plex"  # and asking for it is fine
    assert channel_engine.run_server(TOKENLESS_PLEX, "plex") == "plex"


def test_compose_refuses_an_export_from_a_server_no_longer_set_up(pr, seed):
    seed(LIBRARY)
    _write_json(pr._test_data_dir / "export_summary.json", {"movies": 2, "server": "jellyfin"})
    _write_json(pr._test_data_dir / "config.json", PLEX_CFG)   # Jellyfin removed since
    with pytest.raises(HTTPException) as e:
        _compose(pr)
    assert e.value.status_code == 400 and "no longer set up" in e.value.detail
    assert not (pr._test_data_dir / "channels.draft.json").exists()
    # A Plex export keeps working exactly as before, whatever is set up.
    _write_json(pr._test_data_dir / "export_summary.json", {"movies": 2})
    _write_json(pr._test_data_dir / "config.json", {})
    _compose(pr)
    assert _no_server_anywhere(pr._test_data_dir / "channels.draft.json")


LOCAL_SRC = _src("local", "Home Videos", [("lm", "movies")])
LIBS["lm"] = [_tmovie("Birthday 2010", "l1", 2010)]


def test_plex_export_extra_rows_skip_jellyfin_but_keep_local(monkeypatch, fake_tunarr):
    import export
    read = fake_tunarr([])
    monkeypatch.setattr(export, "tunarr_get",
                        lambda url, path, timeout=60: [PLEX_SRC, JELLY_SRC, LOCAL_SRC])
    movies, shows = export.build_extra_rows_from_tunarr("http://t", {"plex only movie"},
                                                        {"plex only show"})
    assert [r["Title"] for r in movies] == ["Birthday 2010"]  # local kept, Jellyfin not read
    assert shows == []
    assert "jm" not in read and "jt" not in read


@pytest.fixture
def libraries(pr, monkeypatch, fake_tunarr):
    fake_tunarr([PLEX_SRC, JELLY_SRC, LOCAL_SRC])
    monkeypatch.setattr(pr, "_plex_get", lambda url, token, path, timeout=30: {
        "MediaContainer": {"Directory": [{"key": "1", "title": "Movies", "type": "movie"}]}})

    def _list(cfg, server=None):
        _write_json(pr._test_data_dir / "config.json", {"tunarr_url": "http://t", **cfg})
        return {e["key"] for e in pr.list_libraries(server)}
    return _list


def test_library_picker_plex_run_skips_jellyfin(libraries):
    keys = libraries(BOTH_CFG)
    # PLEX_SRC has no uri, so (as on master) its libraries are listed via Tunarr too.
    assert keys == {"plex:1", "tunarr:pm", "tunarr:pt", "tunarr:lm"}


def test_library_picker_jellyfin_run_lists_only_jellyfin(libraries):
    assert libraries(JELLY_CFG) == {"tunarr:jm", "tunarr:jt"}
    assert libraries(BOTH_CFG, "jellyfin") == {"tunarr:jm", "tunarr:jt"}


@pytest.mark.parametrize("argv, titles", [
    (["--tunarr-movie-libs", "", "--tunarr-tv-libs", ""], {"Heat", "Alien", "Frasier"}),
    (["--tunarr-movie-libs", "jm", "--tunarr-tv-libs", ""], {"Heat", "Alien", "Frasier"}),
    (["--tunarr-movie-libs", "", "--tunarr-tv-libs", "jt"], {"Heat", "Alien", "Frasier"}),
    (["--tunarr-movie-libs", "nope", "--tunarr-tv-libs", "jt"], {"Frasier"}),
], ids=["both-empty", "tv-empty", "movies-empty", "movie-lib-not-picked"])
def test_jellyfin_export_empty_selection_means_all(run_export, fake_tunarr, argv, titles):
    fake_tunarr([JELLY_SRC])
    out = run_export(JELLY_CFG, argv)
    assert {r["Title"] for r in _csv_rows(out / "plex_library.csv")} == titles


def test_cli_ignores_stray_arguments(cli, monkeypatch, tmp_path):
    ran = []
    monkeypatch.setattr(cli, "main_menu", lambda: ran.append(cli.SERVER))
    monkeypatch.setattr(cli, "setup_config", lambda: None)
    monkeypatch.setattr(sys, "argv", ["programmarr.py", "whatever", "--help", "-x"])
    cli.main()
    monkeypatch.setattr(sys, "argv", ["programmarr.py", "--server", "jellyfin", "extra"])
    cli.main()
    assert ran == [None, "jellyfin"]
