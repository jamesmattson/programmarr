"""test_channel_server_resolve.py — every channel resolves against ITS server's index (#36).

A channel tagged "server": "jellyfin" plays from Jellyfin; a channel with no `server` key
is Plex, always. Every place that resolves a channel's content — create.py (deploy and the
surgical path's --no-delete creates), the live-channel scheduler, Apply / review / the
editor's Add box, the recipe preview, and the surgical deploy's in-place updates — must use
an index built for that channel's server and never borrow the other server's copy of a
title. Plex-only setups make exactly the calls they always did (the Plex snapshot tests
pin that end to end; the call counts here pin it for a Tunarr that also has Jellyfin).
"""

import asyncio
import json
import sys
import threading
from pathlib import Path

import pytest
from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import channel_engine
import library_cache
from test_jellyfin_sources import _episode, _movie, _source

URL = "http://tunarr.test:8000"
PLEX = _source("plex", "My Plex", [("pm", "movies"), ("pt", "shows")])
JELLY = _source("jellyfin", "My Jellyfin", [("jm", "movies"), ("jt", "shows")])
PROGRAMS = {
    # "Heat" is on BOTH servers: a channel must get its own server's copy.
    "pm": [_movie("Heat", "p-heat", "plexsrc", tmdb="949", plex="11")],
    "pt": [_episode("Cheers", "p-cheers", "plexsrc", tmdb="4471", plex="22")],
    "jm": [_movie("Heat", "j-heat", "jfsrc", tmdb="949", jellyfin="aa"),
           _movie("Alien", "j-alien", "jfsrc", tmdb="348", jellyfin="bb")],
    "jt": [_episode("Frasier", "j-frasier", "jfsrc", tmdb="3452", jellyfin="cc")],
}
BOTH_CFG = {"tunarr_url": URL, "plex_url": "http://plex.test:32400", "plex_token": "tok",
            "jellyfin_url": "http://jf.test:8096", "jellyfin_api_key": "key"}


class FakeTunarr:
    """Tunarr at the api() boundary: media sources, libraries, channels, programming."""

    def __init__(self, sources, channels=(), programming=None):
        self.sources = sources
        self.channels = [dict(c) for c in channels]
        self.current = programming or {}   # channel id -> program ids it plays now
        self.calls = []                    # (method, path)
        self.posted = {}                   # channel id -> program ids POSTed
        self.custom_shows = {}             # custom show id -> its POSTed body

    def api(self, url, method, path, body=None, timeout=60, failure=None):
        self.calls.append((method, path))
        if path == "/api/media-sources":
            return self.sources
        if path == "/api/version":
            return None
        if "/media-libraries/" in path:
            return PROGRAMS[path.split("/media-libraries/")[1].split("/")[0]]
        if path == "/api/transcode_configs":
            return [{"id": "tc"}]
        if path == "/api/custom-shows" and method == "GET":
            return [{"id": i, "name": b["name"]} for i, b in self.custom_shows.items()]
        if path == "/api/custom-shows" and method == "POST":
            show_id = f"cs-{len(self.custom_shows) + 1}"
            self.custom_shows[show_id] = body
            return {"id": show_id}
        if path == "/api/channels" and method == "GET":
            return self.channels
        if path == "/api/channels" and method == "POST":
            ch = body["channel"]
            self.channels.append({"id": ch["id"], "number": ch["number"], "name": ch["name"]})
            return {"id": ch["id"]}
        if path.endswith("/programming") and method == "POST":
            cid = path.split("/")[3]
            self.posted[cid] = _program_ids(body)
            return {}
        if path.endswith("/programming") and method == "GET":
            cid = path.split("/")[3]
            ids = self.current.get(cid, ())
            return {"programs": {pid: {} for pid in ids}, "totalPrograms": len(ids),
                    "lineup": [{"type": "content", "id": pid} for pid in ids]}
        if path.endswith("/programs?limit=1"):
            cid = path.split("/")[3]
            known = {p["id"]: p for lib in PROGRAMS.values() for p in lib}
            return {"result": [known[pid]["program"] for pid in self.current.get(cid, ())
                               if pid in known][:1]}
        if method == "DELETE":
            return {}
        raise AssertionError(f"unexpected Tunarr call {method} {path}")

    def libs_read(self):
        return sorted(p.split("/media-libraries/")[1].split("/")[0]
                      for _, p in self.calls if "/media-libraries/" in p)

    def count(self, method, path=None):
        return sum(1 for m, p in self.calls if m == method and (path is None or p == path))

    def posted_by_name(self):
        names = {c["id"]: c["name"] for c in self.channels}
        return {names.get(cid, cid): ids for cid, ids in self.posted.items()}


def _program_ids(schedule):
    """Every program id a schedule payload names (lineup items or the programs map)."""
    ids = set()
    if isinstance(schedule.get("programs"), dict):
        ids |= set(schedule["programs"])
    for key in ("lineup", "programs", "slots"):
        items = schedule.get(key)
        if isinstance(items, list):
            for it in items:
                if isinstance(it, str):
                    ids.add(it)
                elif isinstance(it, dict):
                    pid = it.get("id") or it.get("programId") or (it.get("program") or {}).get("id")
                    if pid:
                        ids.add(pid)
    return ids


@pytest.fixture
def tunarr(monkeypatch):
    """tunarr(sources, channels=(), programming=None) -> a FakeTunarr wired into
    channel_engine (and create.py, which imports api by name)."""
    import create

    def _make(sources, channels=(), programming=None):
        fake = FakeTunarr(sources, channels, programming)
        monkeypatch.setattr(channel_engine, "api", fake.api)
        monkeypatch.setattr(create, "api", fake.api)
        return fake
    monkeypatch.setattr(channel_engine, "load_franchise_index", lambda data_dir: {})
    # Collections are read from Plex over HTTP: no test here may get that far by accident.
    monkeypatch.setattr(channel_engine, "get_plex_sections",
                        lambda *a, **k: pytest.fail("Plex was asked for its sections"))
    return _make


def _plex(number, name, content, **extra):
    return {"number": number, "name": name, "shuffle": "shuffle", "content": content, **extra}


def _jf(number, name, content, **extra):
    return _plex(number, name, content, server="jellyfin", **extra)


# ── create.py ───────────────────────────────────────────────────────────────────

@pytest.fixture
def deploy(tmp_path, monkeypatch, deterministic):
    """deploy(channels, cfg=BOTH_CFG, argv=()) runs create.py's main() in tmp_path and
    returns (exit code or None, printed output)."""
    import create

    def _run(channels, cfg=BOTH_CFG, argv=()):
        monkeypatch.chdir(tmp_path)
        (tmp_path / "config.json").write_text(json.dumps(cfg))
        (tmp_path / "channels.json").write_text(json.dumps({"channels": channels}))
        monkeypatch.setattr(sys, "argv", ["create.py", *argv])
        import contextlib
        import io
        out = io.StringIO()
        code = None
        with contextlib.redirect_stdout(out):
            try:
                create.main()
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()
    return _run


def _plex_only_calls(fake):
    """The calls, with each new channel's random id blanked out."""
    import re
    return [(m, re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}", "<id>", p)) for m, p in fake.calls]


def test_plex_only_deploy_reads_only_plex_even_when_tunarr_has_jellyfin(tunarr, deploy):
    channels = [_plex(1, "Heat", ["Heat"]), _plex(2, "Cheers", ["Cheers"])]
    with_jf = tunarr([PLEX, JELLY])
    code, out = deploy(channels)
    assert code is None
    assert with_jf.libs_read() == ["pm", "pt"]
    assert with_jf.count("GET", "/api/media-sources") == 1
    assert with_jf.posted_by_name() == {"Heat": {"p-heat"}, "Cheers": {"p-cheers-1"}}
    assert "Indexing Tunarr library...\n" in out and "(Jellyfin)" not in out

    # The same Plex deploy against a Plex-only Tunarr makes exactly the same calls.
    plex_only = tunarr([PLEX])
    deploy(channels)
    assert _plex_only_calls(plex_only) == _plex_only_calls(with_jf)


def test_jellyfin_only_deploy_reads_only_jellyfin(tunarr, deploy):
    fake = tunarr([PLEX, JELLY])
    code, out = deploy([_jf(1, "Heat", ["Heat", "Alien"]), _jf(2, "Frasier", ["Frasier"])])
    assert code is None
    assert fake.libs_read() == ["jm", "jt"]
    assert fake.count("GET", "/api/media-sources") == 1
    assert fake.posted_by_name() == {"Heat": {"j-heat", "j-alien"}, "Frasier": {"j-frasier-1"}}
    assert "Indexing Tunarr library (Jellyfin)..." in out


def test_mixed_deploy_builds_each_index_once_and_never_borrows(tunarr, deploy):
    fake = tunarr([PLEX, JELLY])
    code, out = deploy([
        _plex(1, "Plex Heat", ["Heat", "Alien"]),        # Alien is only on Jellyfin
        _jf(2, "Jelly Heat", ["Heat", "Cheers"]),         # Cheers is only on Plex
        _jf(3, "Jelly Frasier", ["Frasier"]),
    ])
    assert code is None
    assert fake.libs_read() == ["jm", "jt", "pm", "pt"]          # each library once
    assert fake.count("GET", "/api/media-sources") == 2          # once per server
    assert fake.posted_by_name() == {"Plex Heat": {"p-heat"}, "Jelly Heat": {"j-heat"},
                                     "Jelly Frasier": {"j-frasier-1"}}
    # A title missing only because it's on the other server says so.
    assert "Alien (not on this channel's server; it's on Jellyfin)" in out
    assert "Cheers (not on this channel's server; it's on Plex)" in out


@pytest.mark.parametrize("channels", [
    [_jf(1, "Heat", ["Heat"])],
    [_plex(1, "Plex Heat", ["Heat"]), _jf(2, "Jelly Heat", ["Heat"])],
], ids=["jellyfin_only", "mixed"])
def test_jellyfin_channel_without_a_jellyfin_source_stops_before_any_change(tunarr, deploy, channels):
    fake = tunarr([PLEX], channels=[{"id": "old", "number": 9, "name": "Old"}])
    code, out = deploy(channels)
    assert code == 1
    assert "Tunarr has no Jellyfin media source. Add your Jellyfin server to Tunarr" in out
    assert fake.count("DELETE") == 0 and fake.count("POST") == 0
    assert "jm" not in fake.libs_read()      # never read Plex in its place for them


def test_jellyfin_channel_when_jellyfin_isnt_set_up_stops_before_any_change(tunarr, deploy):
    fake = tunarr([PLEX, JELLY], channels=[{"id": "old", "number": 9, "name": "Old"}])
    cfg = {k: v for k, v in BOTH_CFG.items() if not k.startswith("jellyfin")}
    code, out = deploy([_jf(1, "Heat", ["Heat"])], cfg=cfg)
    assert code == 1
    assert "Jellyfin isn't set up in Programmarr" in out
    assert fake.count("DELETE") == 0 and fake.count("POST") == 0
    assert fake.libs_read() == []          # refused before reading any library


def test_from_above_every_channel_still_indexes_plex_as_before(tunarr, deploy):
    """--from filtering out every channel: Plex is indexed exactly as before the server
    split (same lines, same calls), then only channels >= --from are deleted."""
    fake = tunarr([PLEX, JELLY], channels=[{"id": "low", "number": 1, "name": "Low"}])
    code, out = deploy([_plex(1, "Heat", ["Heat"])], argv=["--from", "99"])
    assert code is None
    assert "\nIndexing Tunarr library...\n" in out and "(Jellyfin)" not in out
    assert "  Indexed 1 movies\n" in out and "  Indexed 1 TV shows\n" in out
    assert _plex_only_calls(fake) == [
        ("GET", "/api/media-sources"),
        ("GET", "/api/media-libraries/pm/programs"),
        ("GET", "/api/media-libraries/pt/programs"),
        ("GET", "/api/transcode_configs"),
        ("GET", "/api/channels"),
        ("GET", "/api/custom-shows"),       # the sweep after a run that may delete (#49)
    ]


def test_from_above_every_channel_without_a_plex_source_stops_before_deleting(tunarr, deploy):
    fake = tunarr([JELLY], channels=[{"id": "high", "number": 100, "name": "High"}])
    code, out = deploy([_plex(1, "Heat", ["Heat"])], argv=["--from", "99"])
    assert code == 1 and "requires a Plex-backed Tunarr source" in out
    assert fake.count("DELETE") == 0 and fake.libs_read() == []


def test_no_delete_create_routes_by_server_too(tunarr, deploy):
    """The surgical deploy's create step is create.py --no-delete."""
    fake = tunarr([PLEX, JELLY], channels=[{"id": "old", "number": 9, "name": "Old"}])
    code, _ = deploy([_jf(1, "Heat", ["Heat"])], argv=["--no-delete"])
    assert code is None and fake.count("DELETE") == 0
    assert fake.posted_by_name() == {"Heat": {"j-heat"}}


def test_collection_on_a_jellyfin_channel_is_skipped_and_the_rest_kept(tunarr, deploy):
    fake = tunarr([PLEX, JELLY])
    cfg = {k: v for k, v in BOTH_CFG.items() if not k.startswith("plex")}   # no Plex needed
    code, out = deploy([_jf(1, "Mix", [{"collection": "Action"}, "Alien"])], cfg=cfg)
    assert code is None
    assert "Collection 'Action' skipped" in out and "come in a later version" in out
    assert fake.posted_by_name() == {"Mix": {"j-alien"}}


def test_resolve_content_reports_the_skipped_collection():
    report = {}
    resolved, missing = channel_engine.resolve_content(
        [{"collection": "Action"}], {}, {}, report=report, server="jellyfin")
    assert resolved == [] and missing == ["[collection:Action]"]
    assert "later version" in report["missing"][0]["why"]


# ── the live-channel scheduler ──────────────────────────────────────────────────

@pytest.fixture
def cycle(tmp_path, monkeypatch):
    import scheduler

    def _run(channels, cfg=BOTH_CFG, apply=True):
        monkeypatch.setattr(scheduler, "DATA_DIR", tmp_path)
        monkeypatch.setattr(scheduler, "LOGS_DIR", tmp_path / "logs")
        (tmp_path / "config.json").write_text(json.dumps(cfg))
        (tmp_path / "channels.json").write_text(json.dumps({"channels": channels}))
        return scheduler._run_cycle_blocking(apply=apply)
    return _run


LIVE = [_plex(1, "Plex Heat", ["Heat"], live=True), _jf(2, "Jelly Heat", ["Heat", "Alien"], live=True)]
TUNARR_LIVE = [{"id": "t1", "number": 1, "name": "Plex Heat"},
               {"id": "t2", "number": 2, "name": "Jelly Heat"}]


def test_scheduler_resolves_each_live_channel_against_its_own_server(tunarr, cycle):
    fake = tunarr([PLEX, JELLY], channels=TUNARR_LIVE)
    summary = cycle(LIVE)
    assert summary["error"] is None and summary["skipped"] == []
    assert fake.posted == {"t1": {"p-heat"}, "t2": {"j-heat", "j-alien"}}
    assert fake.libs_read() == ["jm", "jt", "pm", "pt"]


def test_scheduler_skips_an_unreachable_servers_channels_and_updates_the_rest(tunarr, cycle):
    fake = tunarr([PLEX], channels=TUNARR_LIVE, programming={"t2": {"keep-me"}})
    summary = cycle(LIVE)
    assert summary["error"] is None
    assert [(s["number"], "Jellyfin" in s["reason"]) for s in summary["skipped"]] == [(2, True)]
    assert fake.posted == {"t1": {"p-heat"}}        # the Jellyfin channel is never touched
    assert [c["number"] for c in summary["changes"]] == [1]


def test_scheduler_with_no_buildable_index_reports_an_error_and_touches_nothing(tunarr, cycle):
    fake = tunarr([PLEX], channels=TUNARR_LIVE)
    summary = cycle([LIVE[1]])
    assert summary["error"].startswith("library index failed: Tunarr has no Jellyfin media source")
    assert fake.posted == {}


def test_scheduler_plex_only_reads_only_plex(tunarr, cycle):
    fake = tunarr([PLEX, JELLY], channels=TUNARR_LIVE)
    summary = cycle([LIVE[0]])
    assert summary["error"] is None and fake.posted == {"t1": {"p-heat"}}
    assert fake.libs_read() == ["pm", "pt"] and fake.count("GET", "/api/media-sources") == 1


# ── Apply / review / the Add box ──────────────────────────────────────────────────

@pytest.fixture
def editor(tmp_path, monkeypatch):
    from routers import channels_router
    monkeypatch.setattr(channels_router, "DATA_DIR", tmp_path)
    monkeypatch.setattr(library_cache, "_state",
                        {"at": 0.0, "value": None, "generation": 0, "inflight": None})
    monkeypatch.setattr(library_cache, "_server_states", {})
    (tmp_path / "config.json").write_text(json.dumps(BOTH_CFG))
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [
        _plex(1, "Plex Heat", ["Heat", "Alien"]), _jf(2, "Jelly Heat", ["Heat", "Cheers"])]}))
    return channels_router


def test_apply_uses_the_channels_server(tunarr, editor):
    fake = tunarr([PLEX, JELLY], channels=TUNARR_LIVE)
    asyncio.run(editor.apply_channel(2))
    assert fake.posted == {"t2": {"j-heat"}} and fake.libs_read() == ["jm", "jt"]
    asyncio.run(editor.apply_channel(1))
    assert fake.posted["t1"] == {"p-heat"}


def test_apply_on_a_jellyfin_channel_without_a_jellyfin_source_is_refused(tunarr, editor):
    fake = tunarr([PLEX], channels=TUNARR_LIVE)
    with pytest.raises(HTTPException) as e:
        asyncio.run(editor.apply_channel(2))
    assert e.value.status_code == 409 and "Add your Jellyfin server" in e.value.detail
    assert fake.posted == {}


def test_review_uses_the_channels_server(tunarr, editor):
    tunarr([PLEX, JELLY])
    plex = asyncio.run(editor.channel_review(1, refresh=False))
    jelly = asyncio.run(editor.channel_review(2, refresh=False))
    assert [m["label"] for m in plex["missing"]] == ["Alien"]
    assert [m["label"] for m in jelly["missing"]] == ["Cheers"]


def test_lookup_by_server(tunarr, editor):
    tunarr([PLEX, JELLY])
    plex = asyncio.run(editor.library_lookup(title="Heat", kind="", refresh=False, server=""))
    jelly = asyncio.run(editor.library_lookup(title="Heat", kind="", refresh=False, server="jellyfin"))
    assert [m["entry"]["ids"].get("plex") for m in plex["matches"]] == ["plexsrc:11"]
    assert [m["entry"]["ids"].get("jellyfin") for m in jelly["matches"]] == ["jfsrc:aa"]
    alien = asyncio.run(editor.library_lookup(title="Alien", kind="", refresh=False, server=""))
    assert alien["matches"] == []     # a Plex channel's Add box never offers Jellyfin items
    with pytest.raises(HTTPException) as e:
        asyncio.run(editor.library_lookup(title="Heat", kind="", refresh=False, server="emby"))
    assert e.value.status_code == 400


# ── library_cache keyed by server ─────────────────────────────────────────────────

@pytest.fixture
def scans(monkeypatch):
    monkeypatch.setattr(library_cache, "_state",
                        {"at": 0.0, "value": None, "generation": 0, "inflight": None})
    monkeypatch.setattr(library_cache, "_server_states", {})
    seen = []

    def build(url, server=None):
        seen.append(server)
        return channel_engine.LibraryIndex({"which": server or "plex"}, {}, None, server or "plex")
    monkeypatch.setattr(channel_engine, "build_library_index", build)
    return seen


def test_cache_keeps_one_index_per_server(scans):
    plex = library_cache.get(URL)
    jelly = library_cache.get(URL, server="jellyfin")
    assert plex[0] == {"which": "plex"} and jelly[0] == {"which": "jellyfin"}
    assert library_cache.get(URL) is plex and library_cache.get(URL, server="plex") is plex
    assert library_cache.get(URL, server="jellyfin") is jelly
    assert scans == [None, "jellyfin"]      # Plex is built with the call it always was


def test_invalidate_clears_every_server(scans):
    library_cache.get(URL)
    library_cache.get(URL, server="jellyfin")
    library_cache.invalidate()
    library_cache.get(URL)
    library_cache.get(URL, server="jellyfin")
    assert scans == [None, "jellyfin", None, "jellyfin"]


def test_unknown_server_is_refused_and_nothing_cached(scans):
    with pytest.raises(channel_engine.ChannelEngineError):
        library_cache.get(URL, server="emby")
    assert scans == [] and library_cache._server_states == {}


def test_single_flight_per_server(monkeypatch):
    """Two Jellyfin lookups share one scan; a Plex lookup isn't held up by it."""
    monkeypatch.setattr(library_cache, "_state",
                        {"at": 0.0, "value": None, "generation": 0, "inflight": None})
    monkeypatch.setattr(library_cache, "_server_states", {})
    release, started = threading.Event(), threading.Event()
    counts = {None: 0, "jellyfin": 0}

    def build(url, server=None):
        counts[server] += 1
        if server == "jellyfin":
            started.set()
            assert release.wait(5)
        return channel_engine.LibraryIndex({}, {}, None, server or "plex")
    monkeypatch.setattr(channel_engine, "build_library_index", build)

    results = []
    first = threading.Thread(target=lambda: results.append(library_cache.get(URL, server="jellyfin")))
    first.start()
    assert started.wait(5)
    second = threading.Thread(target=lambda: results.append(library_cache.get(URL, server="jellyfin")))
    second.start()
    plex = library_cache.get(URL)               # answered while the Jellyfin scan is stuck
    assert channel_engine.library_server(plex) == "plex"
    release.set()
    first.join(5)
    second.join(5)
    assert counts == {None: 1, "jellyfin": 1}
    assert len(results) == 2 and results[0] is results[1]


def test_invalidate_during_a_jellyfin_scan(monkeypatch):
    """A clear while a Jellyfin scan runs: that scan's result is not stored, and a caller
    after the clear waits for it and then scans fresh — never two scans at once."""
    monkeypatch.setattr(library_cache, "_state",
                        {"at": 0.0, "value": None, "generation": 0, "inflight": None})
    monkeypatch.setattr(library_cache, "_server_states", {})
    release, started = threading.Event(), threading.Event()
    built, running = [], {"n": 0, "max": 0}
    lock = threading.Lock()

    def build(url, server=None):
        assert server == "jellyfin"
        with lock:
            running["n"] += 1
            running["max"] = max(running["max"], running["n"])
            built.append(len(built) + 1)
            n = built[-1]
        if n == 1:
            started.set()
            assert release.wait(5)
        with lock:
            running["n"] -= 1
        return channel_engine.LibraryIndex({"scan": n}, {}, None, "jellyfin")
    monkeypatch.setattr(channel_engine, "build_library_index", build)

    early = []
    first = threading.Thread(target=lambda: early.append(library_cache.get(URL, server="jellyfin")))
    first.start()
    assert started.wait(5)
    library_cache.invalidate()                     # e.g. an Apply landed mid-scan
    late = []
    after = threading.Thread(target=lambda: late.append(library_cache.get(URL, server="jellyfin")))
    after.start()
    release.set()
    first.join(5)
    after.join(5)
    assert early[0][0] == {"scan": 1}              # the caller already waiting gets its scan
    assert late[0][0] == {"scan": 2}               # the later one never gets pre-clear data
    assert running["max"] == 1                     # one scan at a time
    assert library_cache._server_states["jellyfin"]["value"] is late[0]
    assert library_cache._state["value"] is None   # Plex's cache untouched by it


# ── recipe preview ────────────────────────────────────────────────────────────────

def test_recipe_preview_by_server(tunarr, tmp_path, monkeypatch):
    from routers import recipes_router
    monkeypatch.setattr(recipes_router, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(BOTH_CFG))
    fake = tunarr([PLEX, JELLY])
    plex = recipes_router.preview_recipe(recipes_router.PreviewRequest(value="Alien"))
    assert plex["count"] == 0 and fake.libs_read() == ["pm", "pt"]
    jelly = recipes_router.preview_recipe(recipes_router.PreviewRequest(value="Alien", server="jellyfin"))
    assert [m["title"] for m in jelly["matches"]] == ["Alien"]
    with pytest.raises(HTTPException) as e:
        recipes_router.preview_recipe(recipes_router.PreviewRequest(value="Alien", server="emby"))
    assert e.value.status_code == 400


# ── surgical deploy: in-place updates ─────────────────────────────────────────────

def _surgical(pr, deployed, desired, server=None):
    """One Add/Edit deploy. A draft is for one server: a Jellyfin draft carries the
    top-level "server": "jellyfin" compose writes; a Plex draft carries none."""
    data = pr._test_data_dir
    (data / "config.json").write_text(json.dumps(BOTH_CFG))
    (data / "channels.json").write_text(json.dumps({"channels": deployed}))
    draft = {"channels": desired, **({"server": server} if server else {})}
    (data / "channels.draft.json").write_text(json.dumps(draft))

    async def run():
        resp = await pr.run_surgical_deploy()
        return "".join([chunk async for chunk in resp.body_iterator])
    return asyncio.run(run())


DEPLOYED = [_plex(1, "Plex Heat", ["Alien"]), _jf(2, "Jelly Heat", ["Frasier"])]
DESIRED = [_plex(1, "Plex Heat", ["Heat"]), _jf(2, "Jelly Heat", ["Heat"])]


def test_surgical_updates_resolve_against_each_channels_server(tunarr, pr):
    # Each run is for one server; each updates its own channel from its own index.
    fake = tunarr([PLEX, JELLY], channels=TUNARR_LIVE)
    out = _surgical(pr, DEPLOYED, DESIRED[:1])
    assert '"returncode": 0' in out
    out = _surgical(pr, DEPLOYED, DESIRED[1:], server="jellyfin")
    assert '"returncode": 0' in out
    assert fake.posted == {"t1": {"p-heat"}, "t2": {"j-heat"}}


def test_surgical_refuses_a_draft_that_mixes_servers(tunarr, pr):
    """One draft holding both servers' channels (untagged top level = a Plex run with a
    Jellyfin channel in it) is refused before any Tunarr call or file change."""
    fake = tunarr([PLEX, JELLY], channels=TUNARR_LIVE)
    with pytest.raises(HTTPException) as e:
        _surgical(pr, DEPLOYED, DESIRED)
    assert e.value.status_code == 400 and "#2 Jelly Heat" in e.value.detail
    assert fake.calls == [] and fake.posted == {}
    assert json.loads((pr._test_data_dir / "channels.json").read_text()) == {"channels": DEPLOYED}
    assert (pr._test_data_dir / "channels.draft.json").exists()


def test_surgical_update_skips_a_server_tunarr_lacks_and_updates_the_rest(tunarr, pr):
    fake = tunarr([PLEX], channels=TUNARR_LIVE)
    out = _surgical(pr, DEPLOYED, DESIRED[1:], server="jellyfin")
    assert "Not updating #2 Jelly Heat" in out and '"returncode": 1' in out
    assert fake.posted == {}
    out = _surgical(pr, DEPLOYED, DESIRED[:1])
    assert '"returncode": 0' in out
    assert fake.posted == {"t1": {"p-heat"}}
