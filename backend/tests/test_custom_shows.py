"""test_custom_shows.py — a channel's movies play from a Tunarr custom show (#49).

Tunarr 2026.10.4 removed the "movie" slot. Runs every deploy path against the fake Tunarr
(plex_world.py), which refuses that slot unless World(old_tunarr=True).
"""

import asyncio
import json

import pytest

import channel_engine
from plex_world import TUNARR_URL, World

CID = "11111111-2222-4333-8444-aaaabbbbcccc"
OTHER = "11111111-2222-4333-8444-ddddeeeeffff"
NAME = channel_engine.custom_show_name("Movies", CID)
GONE = "Gone [Programmarr 999999999999]"
FILMS = [{"type": "content", "id": "x", "duration": 5}]


def _movie(title, pid, released=None):
    return {"type": "Movie", "title": title, "programs": [
        {"id": pid, "program": {"title": title, "releaseDate": released, "duration": 100}}]}


def _show(show_id):
    return {"type": "TV", "title": show_id, "showId": show_id, "programs": [
        {"id": f"{show_id}-e1", "program": {"title": "e1", "duration": 50}}]}


MOVIES = [_movie("Late", "m2", 900), _movie("Early", "m1", 100)]


@pytest.fixture
def world(monkeypatch, deterministic):
    def _use(**kw):
        w = World(existing_channels=[{"id": CID, "number": 1, "name": "Movies"}], **kw)
        monkeypatch.setattr("urllib.request.urlopen", w.urlopen)
        return w
    return _use


def _shows(**named):
    return {k: {"name": v, "programs": FILMS} for k, v in named.items()}


def _program(shuffle="ordered", resolved=MOVIES, **kw):
    return channel_engine.program_channel(TUNARR_URL, CID, "Movies", shuffle, resolved, **kw)


def _movie_slot(world, cid=CID):
    slot, = [s for s in world.programming[cid]["schedule"]["slots"] if s["type"] != "show"]
    return slot


def _asked(world, method, path):
    return [r for r in world.requests if r["method"] == method and r["url"].endswith(path)]


# ── Pure helpers ───────────────────────────────────────────────────────────────

def test_movies_are_deduped_and_oldest_first():
    items = [_movie("Undated B", "u2"), _movie("Late", "m2", 900), _show("s"), _movie("Undated A", "u1"),
             _movie("Tie B", "t2", 500), _movie("Tie A", "t1", 500), _movie("Late", "m2", 900),
             _movie("Before 1970", "m0", -5)]
    assert [p["id"] for p in channel_engine.movies_in_play_order(items)] == \
        ["m0", "t1", "t2", "m2", "u1", "u2"]


@pytest.mark.parametrize("shuffle,order", [("ordered", "next"), ("shuffle", "shuffle"),
                                           ("block", "shuffle")])
def test_custom_show_slot_replaces_the_movie_slot(shuffle, order):
    slot, = channel_engine.build_schedule(shuffle, MOVIES, custom_show_id="cs")["schedule"]["slots"]
    assert (slot["type"], slot["customShowId"], slot["order"], slot["weight"]) == \
        ("custom-show", "cs", order, 1)


def test_interleaved_weights_are_kept():
    slots = channel_engine.build_schedule(
        "shuffle", [_show("a"), _show("b"), *MOVIES], custom_show_id="cs",
        playback={"structure": "interleaved", "episodes_per_block": 3})["schedule"]["slots"]
    assert [(s["type"], s["order"], s["weight"]) for s in slots] == \
        [("show", "next", 3), ("show", "next", 3), ("custom-show", "next", 2)]


def test_name_round_trips_for_any_channel_name_and_id():
    assert NAME == "Movies [Programmarr %s]" % channel_engine._channel_key(CID)
    for name, cid in [("Movies", CID), ("A [Programmarr] B", CID), ("X", "not-a-uuid"), ("", "x")]:
        key = channel_engine.custom_show_channel_key(channel_engine.custom_show_name(name, cid))
        assert key == channel_engine._channel_key(cid)


def test_channel_ids_that_share_an_end_or_start_get_different_keys():
    ids = [CID, OTHER, "a-channel", "b-channel", "channel-a", "channel-b"]
    assert len({channel_engine._channel_key(i) for i in ids}) == len(ids)


@pytest.mark.parametrize("name", [
    None, "", "Movies", "Movies Movies", "Programmarr", "My Programmarr picks", "[Programmarr]",
    "[Programmarr aaaabbbbcccc]", "Mine [Programmarr aaaabbbb]", "Mine [Programmarr aaaabbbbcccg]",
    "Mine [Programmarr aaaabbbbcccc] copy", "Mine [programmarr aaaabbbbcccc]",
])
def test_other_names_are_never_ours(name):
    assert channel_engine.custom_show_channel_key(name) is None


# ── program_channel ────────────────────────────────────────────────────────────

def test_movies_are_stored_in_order_and_played_from_the_custom_show(world):
    w = world()
    assert _program() is not None
    (sid, show), = w.custom_shows.items()
    assert show["name"] == NAME and [p["id"] for p in show["programs"]] == ["m1", "m2"]
    assert _movie_slot(w)["customShowId"] == sid


def test_swap_deletes_only_this_channels_older_shows(world):
    keep = _shows(other=channel_engine.custom_show_name("Movies", OTHER), migrated="Movies Movies",
                  user="My Programmarr picks")
    w = world(custom_shows={**_shows(old=NAME, older=channel_engine.custom_show_name("Old Name", CID)), **keep})
    assert _program() is not None
    assert set(w.custom_shows) == {*keep, _movie_slot(w)["customShowId"]}
    writes = [(r["method"], r["url"].rsplit("/", 1)[1]) for r in w.writes()]
    assert writes == [("POST", "custom-shows"), ("POST", "programming"),
                      ("DELETE", "old"), ("DELETE", "older")]


@pytest.mark.parametrize("code", [400, 429])
def test_rejected_post_removes_the_new_show_and_keeps_the_old_one(world, capsys, code):
    w = world(custom_shows=_shows(old=NAME), programming={CID: {"was": "playing"}})
    w.broken[("POST", f"/api/channels/{CID}/programming")] = code
    assert _program() is None
    assert set(w.custom_shows) == {"old"} and w.programming[CID] == {"was": "playing"}
    assert f"HTTP {code}" in capsys.readouterr().out


@pytest.mark.parametrize("code", [None, 408, 500, 502, 504])
@pytest.mark.parametrize("accepted", [False, True])
def test_uncertain_post_keeps_both_shows_until_the_next_update(world, monkeypatch, code, accepted):
    """Tunarr may have taken the schedule after all, so its custom show must survive."""
    w = world(custom_shows=_shows(old=NAME))
    path = f"/api/channels/{CID}/programming"
    w.broken[("POST", path)] = code
    if accepted:      # Tunarr saves the schedule, but the caller only sees the failure
        answer = w._tunarr

        def save_then_fail(method, p, body):
            if (method, p) in w.broken:
                w.programming[CID] = body
            return answer(method, p, body)
        monkeypatch.setattr(w, "_tunarr", save_then_fail)
    assert _program() is None
    assert len(w.custom_shows) == 2 and "old" in w.custom_shows
    if accepted:
        assert _movie_slot(w)["customShowId"] in w.custom_shows
    w.broken.clear()
    assert _program() is not None
    assert set(w.custom_shows) == {_movie_slot(w)["customShowId"]}


def test_older_tunarr_gets_the_movie_slot_without_noise(world, capsys):
    w = world(old_tunarr=True)
    assert _program() is not None
    assert _movie_slot(w)["type"] == "movie" and _movie_slot(w)["order"] == "chronological"
    assert capsys.readouterr().out == ""
    w.old_tunarr = False      # upgraded while the web app keeps running
    assert _program() is not None
    assert _movie_slot(w)["type"] == "custom-show"


def test_custom_show_failure_on_current_tunarr_is_reported(world, capsys):
    w = world(custom_shows=_shows(old=NAME))
    w.broken[("POST", "/api/custom-shows")] = 503
    assert _program() is None
    assert set(w.custom_shows) == {"old"}
    out = capsys.readouterr().out
    assert "503 [POST /api/custom-shows]" in out and "/programming]" in out


@pytest.mark.parametrize("resolved,playback", [
    pytest.param([_show("s")], None, id="lost_its_movies"),
    pytest.param(MOVIES, {"structure": "timeline"}, id="timeline"),
])
def test_no_custom_show_needed_clears_the_old_one(world, resolved, playback):
    w = world(custom_shows=_shows(old=NAME, user="Mine"))
    assert _program(resolved=resolved, playback=playback) is not None
    assert set(w.custom_shows) == {"user"} and not _asked(w, "POST", "/api/custom-shows")


def test_a_show_already_gone_counts_as_deleted(world, capsys):
    w = world(custom_shows=_shows(gone=GONE))
    w.broken[("DELETE", "/api/custom-shows/gone")] = 404
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == 1
    assert capsys.readouterr().out == ""
    w.broken[("DELETE", "/api/custom-shows/gone")] = 500
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == 0
    assert "HTTP 500" in capsys.readouterr().out


@pytest.mark.parametrize("reply", [{}, {"shows": [{"id": "old", "name": NAME}]}, "odd", 7, [NAME, None]])
def test_malformed_custom_show_list_deletes_nothing(monkeypatch, reply):
    calls = []

    def fake_api(url, method, path, **kw):
        calls.append(method)
        if method == "POST":
            return {"id": "new"}
        return reply if path == "/api/custom-shows" else []
    monkeypatch.setattr(channel_engine, "api", fake_api)
    assert _program() is not None
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == 0
    assert calls.count("GET") == 2 and "DELETE" not in calls


def test_update_in_place_names_the_channel_when_nothing_can_be_scheduled(world):
    w = world()
    with pytest.raises(channel_engine.ChannelEngineError, match="^Channel #1: no schedule could be built"):
        channel_engine.update_channel_in_place(TUNARR_URL, 1, "ordered", [])
    assert w.writes() == []


def test_failed_custom_show_list_deletes_nothing(world):
    w = world(custom_shows=_shows(old=NAME))
    w.broken[("GET", "/api/custom-shows")] = 500
    assert _program() is not None
    assert "old" in w.custom_shows


def test_nothing_to_schedule_raises_before_touching_tunarr(world):
    w = world()
    with pytest.raises(channel_engine.ChannelEngineError):
        _program(resolved=[])
    assert w.requests == []


# ── Sweep ──────────────────────────────────────────────────────────────────────

def test_sweep_deletes_only_ours_whose_channel_is_gone(world):
    w = world(custom_shows=_shows(live=NAME, gone=GONE, migrated="Gone Movies", user="Mine"))
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == 1
    assert set(w.custom_shows) == {"live", "migrated", "user"}


@pytest.mark.parametrize("path", ["/api/custom-shows", "/api/channels"])
@pytest.mark.parametrize("code", [500, None])
def test_sweep_deletes_nothing_when_a_list_fails(world, path, code):
    w = world(custom_shows=_shows(gone=GONE))
    w.broken[("GET", path)] = code
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == 0
    assert set(w.custom_shows) == {"gone"}


@pytest.mark.parametrize("reply,deleted", [([], 1), ({}, 0), ({"error": "x"}, 0), ([{"name": "no id"}], 0)])
def test_sweep_trusts_an_empty_list_but_not_an_odd_one(monkeypatch, reply, deleted):
    calls = []

    def fake_api(url, method, path, **kw):
        calls.append((method, path))
        if path == "/api/custom-shows":
            return [{"id": "gone", "name": GONE}]
        return reply if path == "/api/channels" else {}
    monkeypatch.setattr(channel_engine, "api", fake_api)
    assert channel_engine.sweep_custom_shows(TUNARR_URL) == deleted
    assert (("DELETE", "/api/custom-shows/gone") in calls) == bool(deleted)


# ── The deploy paths ───────────────────────────────────────────────────────────

DIE_HARD = {"number": 1, "name": "Movies", "shuffle": "ordered", "content": ["Die Hard"]}


def _create(run, tmp_path, w, *argv, channels=(DIE_HARD,)):
    import create
    (tmp_path / "channels.json").write_text(json.dumps({"channels": list(channels)}))
    run(create, list(argv), w)


def test_create_py_wipe_replaces_the_shows(run, tmp_path, world):
    w = world(custom_shows=_shows(old=NAME, user="Mine"))
    _create(run, tmp_path, w)
    cid, = w.created
    assert set(w.custom_shows) == {"user", _movie_slot(w, cid)["customShowId"]}
    assert len(_asked(w, "GET", "/api/custom-shows")) == 1      # the sweep; not one per channel


@pytest.mark.parametrize("argv", [["--protect", "1"], ["--from", "2"]])
def test_create_py_keeps_the_shows_of_surviving_channels(run, tmp_path, world, argv):
    w = world(custom_shows=_shows(old=NAME, gone=GONE))
    _create(run, tmp_path, w, *argv, channels=[{**DIE_HARD, "number": 2, "name": "New"}])
    assert "old" in w.custom_shows and "gone" not in w.custom_shows and len(w.custom_shows) == 2


def test_create_py_probe_leaves_custom_shows_alone(run, tmp_path, world):
    w = world(custom_shows=_shows(gone=GONE))
    _create(run, tmp_path, w, "--probe")
    assert w.writes() == [] and set(w.custom_shows) == {"gone"}


def test_failed_sweep_does_not_fail_the_deploy(run, tmp_path, world, capsys):
    w = world(custom_shows=_shows(gone=GONE))
    w.broken[("GET", "/api/custom-shows")] = 500
    _create(run, tmp_path, w)
    assert "Done: 1 created, 0 skipped" in capsys.readouterr().out and "gone" in w.custom_shows


def test_surgical_deploy_updates_and_sweeps(app, world):
    w = world(custom_shows=_shows(old=NAME, other=channel_engine.custom_show_name("Bye", OTHER), user="Mine"))
    w.existing_channels.append({"id": OTHER, "number": 2, "name": "Bye"})
    bye = {**DIE_HARD, "number": 2, "name": "Bye"}
    app.write("channels.json", {"channels": [{**DIE_HARD, "content": ["Aliens"]}, bye]})
    app.write("planner_state.json", {"managed_names": ["Movies", "Bye"]})
    app.write("channels.draft.json", {"channels": [DIE_HARD]})
    events = app.drain(asyncio.run(app.pr.run_surgical_deploy()))
    assert events[-1]["returncode"] == 0
    assert set(w.custom_shows) == {"user", _movie_slot(w)["customShowId"]}


def test_surgical_deploy_without_deletes_does_not_sweep(app, world):
    w = world(custom_shows=_shows(gone=GONE))
    app.write("channels.json", {"channels": []})
    app.write("channels.draft.json", {"channels": [{**DIE_HARD, "number": 2, "name": "New"}]})
    app.drain(asyncio.run(app.pr.run_surgical_deploy()))
    assert "gone" in w.custom_shows and not _asked(w, "GET", "/api/custom-shows")


def test_save_and_apply_swaps_the_show(app, world):
    from routers import channels_router
    w = world(custom_shows=_shows(old=NAME))
    app.write("channels.json", {"channels": [DIE_HARD]})
    assert asyncio.run(channels_router.apply_channel(1))["ok"]
    assert set(w.custom_shows) == {_movie_slot(w)["customShowId"]}


def test_live_update_swaps_the_show(app, world):
    import scheduler
    w = world(custom_shows=_shows(old=NAME))
    app.write("channels.json", {"channels": [{**DIE_HARD, "live": True}]})
    assert scheduler._run_cycle_blocking(apply=True)["changes"][0]["applied"]
    assert set(w.custom_shows) == {_movie_slot(w)["customShowId"]}


# ── Live channels: has it changed? ─────────────────────────────────────────────

BIG = ["Frasier", "Die Hard", "Aliens", "Airplane!", "Mad Max"]


@pytest.fixture
def live(app, world, monkeypatch):
    """A live channel just deployed with more than Tunarr's lineup has room for: Frasier
    and the first movie air. Returns (world, cycle); cycle(content) runs one cycle."""
    import scheduler
    w = world()

    def cycle(content=BIG, apply=True, **extra):
        app.write("channels.json", {"channels": [{"number": 1, "name": "Movies", "shuffle": "ordered",
                                                  "live": True, "content": list(content), **extra}]})
        w.requests.clear()
        return asyncio.run(scheduler.run_cycle(apply=apply, only=1))
    w.lineup_fits = 1 + sum(p["program"]["show"]["title"] == "Frasier"
                            for p in w.servers[0].tunarr_episodes)
    monkeypatch.setattr(scheduler, "deploy_lock", asyncio.Lock())
    assert cycle()["changed"] == 1
    return w, cycle


def _contents_reads(world):
    return [r for r in world.requests if "/api/custom-shows/" in r["url"] and r["method"] == "GET"]


def test_unchanged_big_movie_channel_is_left_alone(live):
    w, cycle = live
    for apply in (True, False):
        summary = cycle(apply=apply)
        assert summary["changes"] == summary["skipped"] == [] and w.writes() == []
        assert len(_contents_reads(w)) == 1


@pytest.mark.parametrize("content,added,removed", [
    (BIG + ["Caddyshack"], 1, 0),
    (BIG[:-1], 0, 1),                                   # one that wasn't airing
    ([*BIG[:-1], "Caddyshack"], 1, 1),
])
def test_movie_changes_are_seen_and_counted(live, content, added, removed):
    w, cycle = live
    for apply in (False, True):                         # a dry run says the same
        change, = cycle(content, apply=apply)["changes"]
        assert (change["added_count"], change["removed_count"]) == (added, removed)
    assert cycle(content)["changes"] == []


def test_tv_changes_are_seen(live):
    w, cycle = live
    episodes = w.lineup_fits - 1
    change, = cycle(BIG[1:], apply=False)["changes"]
    assert (change["added_count"], change["removed_count"]) == (0, episodes)
    change, = cycle([*BIG, "Cheers"], apply=False)["changes"]
    assert change["added"][0].startswith("Cheers") and change["removed_count"] == 0


@pytest.mark.parametrize("broken", [500, 503, None, "object", "ids"])
def test_unreadable_custom_show_skips_the_channel(live, monkeypatch, broken):
    w, cycle = live
    if isinstance(broken, str):
        shape = {"object": {"total": 0, "result": []}, "ids": [{"type": "custom"}]}[broken]
        real = channel_engine.api
        monkeypatch.setattr(channel_engine, "api", lambda url, method, path, *a, **k: shape
                            if path.endswith("/programs") and "custom-shows" in path
                            else real(url, method, path, *a, **k))
    else:
        w.broken[("GET", f"/api/custom-shows/{_movie_slot(w)['customShowId']}/programs")] = broken
    summary = cycle([*BIG, "Caddyshack"])
    assert [s["reason"] for s in summary["skipped"]] == ["could not read programming"]
    assert summary["changes"] == [] and w.writes() == []


@pytest.mark.parametrize("status", [200, 404])
def test_deleted_custom_show_is_made_again(live, status):
    """Tunarr keeps airing the lineup it already has, so the ids alone still match."""
    w, cycle = live
    w.lineup_fits = None
    sid = _movie_slot(w)["customShowId"]
    del w.custom_shows[sid]
    if status == 404:
        w.broken[("GET", f"/api/custom-shows/{sid}/programs")] = 404
    assert cycle()["changes"][0]["applied"]
    assert _movie_slot(w)["customShowId"] in w.custom_shows
    assert cycle()["changes"] == []


def test_custom_show_made_by_tunarrs_upgrade_is_read_but_never_deleted(live):
    w, cycle = live
    sid = _movie_slot(w)["customShowId"]
    w.custom_shows["theirs"] = {**w.custom_shows.pop(sid), "name": "Movies Movies"}
    _movie_slot(w)["customShowId"] = "theirs"
    before = json.dumps(w.custom_shows["theirs"])
    assert cycle()["changes"] == [] and w.writes() == []
    assert cycle([*BIG, "Caddyshack"])["changes"][0]["applied"]
    assert json.dumps(w.custom_shows["theirs"]) == before


def test_only_one_custom_show_is_read(live):
    w, cycle = live
    slots = w.programming[CID]["schedule"]["slots"]
    slots.append({**_movie_slot(w), "id": "another", "customShowId": "another"})
    assert cycle()["changes"] == [] and len(_contents_reads(w)) == 1


@pytest.mark.parametrize("kind", ["tv", "timeline", "old_tunarr"])
def test_channels_without_a_custom_show_need_no_extra_request(live, kind):
    w, cycle = live
    w.lineup_fits = None
    w.old_tunarr = kind == "old_tunarr"
    content = ["Frasier"] if kind == "tv" else [*BIG, "Caddyshack"]
    extra = {"playback": {"structure": "timeline"}} if kind == "timeline" else {}
    assert cycle(content, **extra)["changes"][0]["applied"]
    assert cycle(content, **extra)["changes"] == []
    assert w.writes() == [] and _contents_reads(w) == []
