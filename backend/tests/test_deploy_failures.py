"""test_deploy_failures.py — a deploy where some channels fail says so, and channels.json
records what Tunarr really has, so trying again picks up just what's missing (#49).

Runs the real scripts and routes against the fake Tunarr (plex_world.py).
"""

import asyncio
import json

import pytest
from fastapi import HTTPException

import channel_engine
import scheduler
from create import EXIT_PARTIAL
from plex_world import TUNARR_URL, World, programming_payload
from test_channel_server_resolve import PLEX, FakeTunarr


def _ch(number, name, *content, **extra):
    return {"number": number, "name": name, "shuffle": "ordered",
            "content": list(content) or ["Die Hard"], **extra}


def _names(world):
    return {c["name"] for c in world.all_channels()}


def _show_owners(world):
    """Channel names in the custom shows left in Tunarr."""
    return {s["name"].split(" [Programmarr")[0] for s in world.custom_shows.values()}


# ── update_channel_in_place and its callers ────────────────────────────────────

@pytest.fixture
def one(app):
    world = app.use(World(existing_channels=[{"id": "t-1", "number": 1, "name": "One"}]))
    app.write("channels.json", {"channels": [_ch(1, "One", live=True)]})
    return world


def test_refused_update_raises_with_tunarrs_reason(one):
    one.broken_channels[("program", "One")] = 400
    items = [{"type": "Movie", "title": "x", "programs": [{"id": "x", "program": {"duration": 5}}]}]
    with pytest.raises(channel_engine.ChannelEngineError,
                       match=r"^Channel #1: Tunarr did not accept the programming \(HTTP 400 .*fake refusal\)$"):
        channel_engine.update_channel_in_place(TUNARR_URL, 1, "ordered", items)
    one.broken[("POST", "/api/custom-shows")] = 503      # the reason is this, not the movie slot
    with pytest.raises(channel_engine.ChannelEngineError, match=r"HTTP 503 \[POST /api/custom-shows"):
        channel_engine.update_channel_in_place(TUNARR_URL, 1, "ordered", items)


def test_save_and_apply_reports_a_refused_update(app, one):
    from routers import channels_router
    one.broken_channels[("program", "One")] = 400
    with pytest.raises(HTTPException) as e:
        asyncio.run(channels_router.apply_channel(1))
    assert e.value.status_code == 409 and "did not accept" in e.value.detail


def test_scheduler_skips_a_refused_update_and_gives_it_no_badge(app, one):
    one.broken_channels[("program", "One")] = 400
    summary = scheduler._run_cycle_blocking(apply=True)
    assert summary["changes"] == [] and "did not accept" in summary["skipped"][0]["reason"]
    assert "changed_at" not in app.read("recipe_state.json")["1"]


# ── create.py ──────────────────────────────────────────────────────────────────

def _create(run, tmp_path, world, channels, *argv):
    """Runs create.py; returns (exit code, the failed channels in --result)."""
    import create
    (tmp_path / "channels.json").write_text(json.dumps({"channels": channels}))
    code = 0
    try:
        run(create, ["--result", "r.json", *argv], world)
    except SystemExit as e:
        code = e.code
    return code, json.loads((tmp_path / "r.json").read_text())["failed"]


def test_failures_exit_partial_after_the_rest_were_created(run, tmp_path, capsys):
    w = World()
    w.broken_channels = {("create", "A"): 500, ("program", "B"): 400}
    code, failed = _create(run, tmp_path, w, [
        _ch(1, "A"), _ch(2, "B"), _ch(3, "C"), _ch(4, "D", "Not A Real Title")])
    assert code == EXIT_PARTIAL == 3
    assert failed == [{"number": 1, "name": "A"}, {"number": 2, "name": "B"}]
    assert _names(w) == {"C"} and _show_owners(w) == {"C"}
    out = capsys.readouterr().out
    assert "Done: 1 created, 3 skipped\nFailed (2): #1 A, #2 B\n" in out


def test_no_content_is_not_a_failure(run, tmp_path):
    assert _create(run, tmp_path, World(), [_ch(1, "A", "Not A Real Title"), _ch(2, "B")]) == (0, [])


@pytest.mark.parametrize("extra", [[], [_ch(3, "Empty", "Not A Real Title")]])
def test_nothing_created_exits_1(run, tmp_path, extra):
    """Deleting channels, or skipping one the library has nothing for, is not creating."""
    w = World(existing_channels=[{"id": "t-9", "number": 9, "name": "Wiped"}])
    w.broken_channels = {("program", "A"): 400, ("create", "B"): 500}
    code, failed = _create(run, tmp_path, w, [_ch(1, "A"), _ch(2, "B"), *extra])
    assert (code, len(failed)) == (1, 2) and _names(w) == set()


def test_stopping_before_the_end_exits_1(run, tmp_path):
    w = World()
    w.broken[("GET", "/api/channels")] = 500
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [_ch(1, "A")]}))
    import create
    with pytest.raises(SystemExit) as e:
        run(create, [], w)
    assert e.value.code == 1


def test_unbuildable_schedule_is_a_failure_and_leaves_no_channel(run, tmp_path, monkeypatch):
    monkeypatch.setattr(channel_engine, "build_schedule", lambda *a, **k: None)
    w = World()
    code, failed = _create(run, tmp_path, w, [_ch(1, "A")])
    assert (code, len(failed)) == (1, 1)
    assert _names(w) == set() and w.custom_shows == {}


@pytest.mark.parametrize("argv", [[], ["--no-delete"]])
@pytest.mark.parametrize("code", [400, 504, None])
def test_failed_new_channel_is_removed_with_its_custom_show(run, tmp_path, code, argv):
    other = {"name": "Gone [Programmarr 999999999999]", "programs": []}
    w = World(existing_channels=[{"id": "t-9", "number": 9, "name": "Kept"}],
              custom_shows={"gone": other, "user": {"name": "Mine", "programs": []},
                            "kept": {"name": channel_engine.custom_show_name("Kept", "t-9"), "programs": []}})
    w.broken_channels = {("program", "A"): code}
    assert _create(run, tmp_path, w, [_ch(1, "A"), _ch(2, "B")], "--protect", "9", *argv)[0] == EXIT_PARTIAL
    assert _names(w) == {"B", "Kept"}
    # Only a run that deletes channels sweeps other channels' leftovers.
    assert _show_owners(w) == {"B", "Mine", "Kept"} | ({"Gone"} if argv else set())


def test_failed_new_channel_that_cannot_be_removed_is_reported(run, tmp_path, capsys):
    w = World()
    w.broken_channels = {("program", "A"): 504, ("delete", "A"): 500}
    _create(run, tmp_path, w, [_ch(1, "A")])
    assert "Could not remove the unfinished channel #1" in capsys.readouterr().out
    assert _show_owners(w) == {"A"}      # the channel is still there and may be playing it


# ── Nuke ───────────────────────────────────────────────────────────────────────

def _nuke(app, draft, protected=()):
    return _nuke_done(app, draft, protected)["returncode"]


def _nuke_done(app, draft, protected=()):
    app.write("channels.draft.json", {"channels": draft})
    sels = [app.pr.DeploySelection(original_number=c["number"], deploy_number=c["number"], include=True)
            for c in draft]
    events = app.drain(asyncio.run(app.pr.run_deploy_selective(
        app.pr.DeployRequest(selections=sels, protected_numbers=list(protected)))))
    dones = [e for e in events if e["type"] == "done"]
    assert dones == events[-1:]
    return dones[0]


def _record(app):
    return {c["name"]: c for c in app.read("channels.json")["channels"]}


def test_nuke_records_what_worked_and_keeps_the_draft(app):
    w = app.use(World(existing_channels=[{"id": "t-9", "number": 9, "name": "Kept"},
                                         {"id": "t-8", "number": 8, "name": "Wiped"}]))
    app.write("channels.json", {"channels": [_ch(9, "Kept"), _ch(8, "Wiped")]})
    draft = [_ch(1, "A"), _ch(2, "B"), _ch(3, "Empty", "Not A Real Title")]
    w.broken_channels = {("program", "A"): 400}
    done = _nuke_done(app, draft, protected=[9])
    assert done["returncode"] == EXIT_PARTIAL
    assert done["partial"] is True and done["failed"] == [{"number": 1, "name": "A"}]
    assert set(_record(app)) == {"B", "Empty", "Kept"}
    assert app.read("planner_state.json")["managed_names"] == ["B", "Empty"]
    assert app.read("channels.draft.json")["channels"] == draft
    assert app.read("deploy_temp.json") is None and app.read("deploy_result.json") is None

    w.broken_channels = {}      # trying again
    done = _nuke_done(app, draft, protected=[9])
    assert done["returncode"] == 0 and not {"partial", "failed"} & set(done)
    assert set(_record(app)) == {"A", "B", "Empty", "Kept"} and _names(w) == {"A", "B", "Kept"}
    assert app.read("channels.draft.json") is None and app.read("deploy_result.json") is None


def _stale(number, name):
    """A result file an earlier run left behind."""
    return {"undeleted": [], "done": [{"number": number, "name": name}], "failed": [], "in_progress": None}


def _crash(monkeypatch):
    import create

    def boom(*a, **k):
        raise RuntimeError("create.py died")
    monkeypatch.setattr(create, "resolve_content", boom)


def test_nuke_that_dies_early_records_nothing(app, monkeypatch):
    app.use(World())
    app.write("channels.json", {"channels": [_ch(1, "Old")]})
    app.write("deploy_result.json", _stale(1, "A"))      # must not count as this run's
    _crash(monkeypatch)
    assert _nuke(app, [_ch(1, "A")]) == 1
    assert set(_record(app)) == {"Old"}
    assert app.read("planner_state.json") is None and app.read("channels.draft.json")


def test_nuke_where_every_channel_failed_is_not_partial(app):
    w = app.use(World(existing_channels=[{"id": "t-8", "number": 8, "name": "Wiped"}]))
    w.broken_channels = {("program", "A"): 400}
    done = _nuke_done(app, [_ch(1, "A"), _ch(2, "Empty", "Not A Real Title")])
    assert done["returncode"] == 1 and "partial" not in done
    assert _names(w) == set()


def test_nuke_that_could_not_be_recorded_is_not_partial(app, monkeypatch):
    w = app.use(World())
    w.broken_channels = {("program", "A"): 400}

    def boom(*a):
        raise OSError("disk full")
    monkeypatch.setattr(app.pr, "_reconcile_channels_json", boom)
    done = _nuke_done(app, [_ch(1, "A"), _ch(2, "B")])
    assert done["returncode"] == EXIT_PARTIAL and "partial" not in done


# ── Add/Edit ───────────────────────────────────────────────────────────────────

@pytest.fixture
def edit(app):
    """An Add/Edit deploy with two of each: updates, deletes, creates."""
    names = ["Up1", "Up2", "Del1", "Del2"]
    app.write("channels.json", {"channels": [_ch(i, n) for i, n in enumerate(names, 1)] + [_ch(5, "Hand")]})
    app.write("planner_state.json", {"managed_names": names})
    app.write("channels.draft.json", {"channels": [
        _ch(6, "Up1", "Aliens"), _ch(7, "Up2", "Aliens"), _ch(8, "New1"), _ch(9, "New2")]})
    return app.use(World(existing_channels=[
        {"id": f"t-{i}", "number": i, "name": n} for i, n in enumerate([*names, "Hand"], 1)]))


def _surgical(app):
    done, out = _surgical_done(app)
    return done["returncode"], out


def _surgical_done(app):
    events = app.drain(asyncio.run(app.pr.run_surgical_deploy()))
    dones = [e for e in events if e["type"] == "done"]
    assert dones == events[-1:]      # one, and last
    return dones[0], "\n".join(e["text"] for e in events if e["type"] == "line")


def _numbers(channels):
    return {c["name"]: c["number"] for c in channels}


FINAL = {"Up1": 1, "Up2": 2, "Hand": 5, "New1": 8, "New2": 9}


def test_surgical_records_reality_and_a_retry_converges(app, edit):
    draft = app.read("channels.draft.json")
    edit.broken_channels = {("program", "Up1"): 400, ("delete", "Del1"): 500, ("program", "New1"): 504}
    done, out = _surgical_done(app)
    assert done["returncode"] == 1 and done["partial"] is True
    assert _numbers(done["failed"]) == {"Up1": 1, "Del1": 3, "New1": 8}
    assert "Tunarr did not delete the channel" in out and "not created: #8 New1" in out
    assert "✓ Deleted #3" not in out and "✓ Updated #1" not in out

    rec = _record(app)
    assert _numbers(rec.values()) == {"Up1": 1, "Up2": 2, "Del1": 3, "Hand": 5, "New2": 9}
    assert _numbers(rec.values()) == _numbers(edit.all_channels())
    assert rec["Up1"]["content"] == ["Die Hard"] and rec["Up2"]["content"] == ["Aliens"]
    assert set(app.read("planner_state.json")["managed_names"]) == {"Up1", "Up2", "Del1", "New2"}
    assert app.read("channels.draft.json") == draft
    assert app.read("surgical_result.json") is None
    assert _show_owners(edit) == {"Up2", "New2"}

    edit.broken_channels = {}
    done, out = _surgical_done(app)
    assert done == {"type": "done", "returncode": 0, "log": "surgical"}
    assert "1 create, 1 delete, 1 update, 2 unchanged, 1 foreign" in out
    assert _numbers(_record(app).values()) == FINAL == _numbers(edit.all_channels())
    assert app.read("planner_state.json")["managed_names"] == ["Up1", "Up2", "New1", "New2"]
    assert app.read("channels.draft.json") is None


NEW_FAIL = {("program", "New1"): 400, ("create", "New2"): 500}
UP_FAIL = {("program", "Up1"): 400, ("program", "Up2"): 400}


def test_surgical_with_updates_but_every_create_failed_is_partial(app, edit):
    """create.py exits 1 here, as it does when it dies."""
    edit.broken_channels = NEW_FAIL
    done, _ = _surgical_done(app)
    assert done["returncode"] == 1 and done["partial"] is True
    assert _numbers(done["failed"]) == {"New1": 8, "New2": 9}


def test_surgical_with_creates_but_every_update_failed_is_partial(app, edit):
    edit.broken_channels = UP_FAIL
    done, _ = _surgical_done(app)
    assert done["returncode"] == 1 and done["partial"] is True
    assert _numbers(done["failed"]) == {"Up1": 1, "Up2": 2}


@pytest.mark.parametrize("new,broken", [
    ([_ch(8, "New1"), _ch(9, "New2")], {**UP_FAIL, **NEW_FAIL}),
    ([_ch(8, "New1", "Not A Real Title")], UP_FAIL),
], ids=["all_failed", "create_was_skipped"])
def test_surgical_that_only_deleted_is_not_partial(app, edit, new, broken):
    app.write("channels.draft.json", {"channels": [
        _ch(6, "Up1", "Aliens"), _ch(7, "Up2", "Aliens"), *new]})
    edit.broken_channels = broken
    done, out = _surgical_done(app)
    assert done["returncode"] == 1 and "partial" not in done and "✓ Deleted #3" in out


def test_surgical_that_stops_after_an_update_is_not_partial(app, edit, monkeypatch):
    def boom(url):
        raise RuntimeError("odd")
    monkeypatch.setattr(channel_engine, "sweep_custom_shows", boom)
    done, out = _surgical_done(app)
    assert "Deploy stopped: odd" in out and "✓ Updated #1" in out
    assert done["returncode"] == 1 and "partial" not in done


def test_surgical_when_create_py_cannot_start_is_not_partial(app, edit, monkeypatch):
    async def no_start(*a):
        yield f"data: {json.dumps({'type': 'done', 'returncode': -1, 'error': 'no python'})}\n\n"
    monkeypatch.setattr(app.pr, "_stream", no_start)
    done, out = _surgical_done(app)
    assert "✓ Updated #1" in out and done["returncode"] == 1 and "partial" not in done


def test_surgical_does_not_take_a_failed_list_for_a_missing_channel(app, edit):
    app.write("channels.draft.json", {"channels": [_ch(6, "Up1"), _ch(7, "Up2")]})   # deletes only
    edit.broken[("GET", "/api/channels")] = 500
    code, out = _surgical(app)
    assert code == 1 and "could not read Tunarr's channel list" in out and "not in Tunarr" not in out
    assert {"Del1", "Del2"} <= set(_record(app))


def test_surgical_delete_of_a_channel_already_gone_is_fine(app, edit, monkeypatch):
    """Missing from the list is a skip; vanishing between the list and the delete is a 404."""
    edit.existing_channels = [c for c in edit.existing_channels if c["name"] != "Del1"]
    edit.broken[("DELETE", "/api/channels/t-4")] = 404
    code, out = _surgical(app)
    assert code == 0 and "(#3 not in Tunarr — skipped)" in out
    assert not {"Del1", "Del2"} & set(_record(app))


def test_surgical_when_create_py_dies_counts_every_create_as_failed(app, edit, monkeypatch):
    app.write("surgical_result.json", _stale(8, "New1"))
    _crash(monkeypatch)
    done, out = _surgical_done(app)
    assert done["returncode"] == 1 and "partial" not in done
    assert "not created: #8 New1, #9 New2" in out
    assert set(_record(app)) == {"Up1", "Up2", "Hand"}
    assert app.read("planner_state.json")["managed_names"] == ["Up1", "Up2"]


def test_surgical_error_after_create_py_succeeded_is_not_masked(app, edit, monkeypatch):
    def boom(*a):
        raise RuntimeError("disk full")
    monkeypatch.setattr(channel_engine, "merge_deployed_numbers", boom)
    edit.broken_channels = {("program", "Up2"): 400}
    done, out = _surgical_done(app)
    assert done["returncode"] == 1 and "partial" not in done
    assert "could not save channels.json: disk full" in out
    assert app.read("channels.draft.json") is not None


def test_surgical_unexpected_error_in_one_update_does_not_stop_the_rest(app, edit, monkeypatch):
    real = channel_engine.update_channel_in_place

    def flaky(url, n, *a, **k):
        if n == 1:
            raise KeyError("odd")
        return real(url, n, *a, **k)
    monkeypatch.setattr(channel_engine, "update_channel_in_place", flaky)
    assert _surgical(app)[0] == 1
    assert _record(app)["Up1"]["content"] == ["Die Hard"] and "New1" in _record(app)


def test_surgical_with_a_failing_exit_but_everything_made_has_no_empty_list(app, edit, monkeypatch):
    real = app.pr._stream

    async def exits_1(*a):
        async for chunk in real(*a):
            yield chunk.replace('"returncode": 0', '"returncode": 1')
    monkeypatch.setattr(app.pr, "_stream", exits_1)
    code, out = _surgical(app)
    assert code == 1 and "create.py ended with an error" in out and "not created" not in out
    assert _numbers(_record(app).values()) == FINAL


def test_surgical_never_deletes_a_different_channel_on_our_number(app, edit):
    next(c for c in edit.existing_channels if c["number"] == 3)["name"] = "Somebody Else's"
    next(c for c in edit.existing_channels if c["number"] == 4)["name"] = " dEL2 "     # still ours
    code, out = _surgical(app)
    assert code == 0 and "(#3 is now 'Somebody Else's' in Tunarr, not ours — left alone)" in out
    assert "✓ Deleted #3" not in out and "✓ Deleted #4" in out
    assert _numbers(edit.all_channels()) == {**FINAL, "Somebody Else's": 3}
    assert _numbers(_record(app).values()) == FINAL
    assert "Del1" not in app.read("planner_state.json")["managed_names"]


# ── A channel we made is never lost from the record ────────────────────────────
# If one is, every retry fails: Tunarr refuses a number that's taken.

def _converges(app, world):
    """A retry finishes the job, whatever went wrong before."""
    world.broken_channels = {}
    code, out = _surgical(app)
    assert code == 0, out
    assert _numbers(_record(app).values()) == FINAL == _numbers(world.all_channels())
    assert app.read("planner_state.json")["managed_names"] == ["Up1", "Up2", "New1", "New2"]
    assert app.read("channels.draft.json") is None
    assert _show_owners(world) == {"Up1", "Up2", "New1", "New2"}


@pytest.fixture
def lock(monkeypatch):
    """A fresh deploy_lock: one that was ever waited on stays tied to that event loop."""
    monkeypatch.setattr(scheduler, "deploy_lock", asyncio.Lock())
    return lambda: scheduler.deploy_lock.locked()


@pytest.mark.parametrize("last_seen", ['"start"', "Updating #1", "Creating 2", "Done: 2 created"])
def test_surgical_finishes_when_the_browser_goes_away(app, edit, lock, last_seen):
    async def go():
        body = (await app.pr.run_surgical_deploy()).body_iterator
        async for chunk in body:
            if last_seen in chunk:
                break
        await body.aclose()
        await asyncio.gather(*app.pr._running_deploys)
    asyncio.run(go())
    assert not lock()
    assert _numbers(_record(app).values()) == FINAL == _numbers(edit.all_channels())
    assert app.read("channels.draft.json") is None


def test_the_lock_is_held_until_an_abandoned_deploy_ends(app, lock, monkeypatch):
    """Nuke too: create.py is still changing Tunarr after the browser left."""
    app.use(World())
    app.write("channels.draft.json", {"channels": [_ch(1, "A")]})
    real = app.pr._stream

    async def go():
        finish = asyncio.Event()

        async def slow(*a):
            async for chunk in real(*a):
                if '"done"' in chunk:
                    await finish.wait()
                yield chunk
        monkeypatch.setattr(app.pr, "_stream", slow)
        body = (await app.pr.run_deploy_selective(app.pr.DeployRequest(selections=[
            app.pr.DeploySelection(original_number=1, deploy_number=1, include=True)]))).body_iterator
        await body.__anext__()
        await body.aclose()
        await asyncio.sleep(0)
        assert lock()
        finish.set()
        await asyncio.gather(*app.pr._running_deploys)
    asyncio.run(go())
    assert not lock() and set(_record(app)) == {"A"}


def test_surgical_cut_off_by_a_shutdown_still_records_what_was_done(app, edit, lock, monkeypatch):
    real = app.pr._stream

    async def never_ends(*a):
        async for chunk in real(*a):
            if '"done"' in chunk:
                await asyncio.Event().wait()
            yield chunk
    monkeypatch.setattr(app.pr, "_stream", never_ends)
    edit.broken_channels = {("program", "New2"): 400}

    async def go():
        async for chunk in (await app.pr.run_surgical_deploy()).body_iterator:
            if "Failed (1)" in chunk:
                break
        await asyncio.sleep(0)
        task, = app.pr._running_deploys
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    assert not lock()
    assert _numbers(_record(app).values()) == {"Up1": 1, "Up2": 2, "Hand": 5, "New1": 8}
    monkeypatch.setattr(app.pr, "_stream", real)
    _converges(app, edit)


@pytest.fixture
def killed(app, edit, lock, monkeypatch):
    """The whole app was killed with New1 made and New2 half made: Tunarr has both, the files
    are as they were at that moment."""
    revive = _die_at(monkeypatch, "New2", programmed=True)
    real, files = app.pr._stream, {}

    async def hangs(*a):
        async for chunk in real(*a):
            if '"done"' in chunk:
                files.update({p: p.read_bytes() for p in app.data.glob("*.json")})
                await asyncio.Event().wait()
            yield chunk
    monkeypatch.setattr(app.pr, "_stream", hangs)

    async def go():
        async for chunk in (await app.pr.run_surgical_deploy()).body_iterator:
            if "killed" in chunk:
                break
        while not files:
            await asyncio.sleep(0)
    asyncio.run(go())
    for p, data in files.items():
        p.write_bytes(data)
    monkeypatch.setattr(app.pr, "_stream", real)
    revive()
    assert "New1" not in _record(app) and {"New1", "New2"} <= _names(edit)
    return edit


def test_retry_after_the_app_was_killed_converges(app, killed):
    made = next(c["id"] for c in killed.all_channels() if c["name"] == "New1")
    _converges(app, killed)
    assert made in {c["id"] for c in killed.all_channels()}      # kept, not made again
    assert app.read("surgical_result.json") is None and app.read("surgical_create_temp.json") is None


def test_what_a_killed_deploy_made_is_saved_before_anything_else(app, killed, monkeypatch):
    """So a retry that fails too doesn't lose it again."""
    def boom(url):
        raise channel_engine.ChannelEngineError("Tunarr is down")
    monkeypatch.setattr(channel_engine, "build_library_index", boom)
    assert _surgical(app)[0] == 1
    assert _numbers(_record(app).values()) == {"Up1": 1, "Up2": 2, "Del1": 3, "Del2": 4, "Hand": 5, "New1": 8}
    assert "New1" in app.read("planner_state.json")["managed_names"]


def test_leftovers_of_another_draft_are_ignored(app, killed):
    draft = app.read("channels.draft.json")
    draft["channels"][2]["content"] = ["Aliens"]      # New1 is not what that deploy made
    app.write("channels.draft.json", draft)
    code, out = _surgical(app)
    assert "interrupted" not in out and "Cleared the unfinished" not in out
    assert code == 1 and "New1" not in _record(app)
    assert app.read("surgical_result.json") is None


def _delete_by_hand(world, *names):
    for cid in [cid for cid, c in world.created.items() if c["name"] in names]:
        del world.created[cid]


@pytest.mark.parametrize("gone", [["New1", "New2"], ["New1"]])
def test_channels_deleted_by_hand_after_the_kill_are_made_again(app, killed, gone):
    _delete_by_hand(killed, *gone)
    _converges(app, killed)


def test_only_the_deleted_one_of_two_finished_channels_is_made_again(app, killed):
    """Even with its name on another number."""
    app.write("surgical_result.json", {**_stale(8, "New1"), "done": [
        {"number": 8, "name": "New1"}, {"number": 9, "name": "New2"}]})
    kept = next(c["id"] for c in killed.all_channels() if c["name"] == "New2")
    _delete_by_hand(killed, "New1")
    killed.existing_channels += [{"id": "t-20", "number": 20, "name": "New1"}]
    code, out = _surgical(app)
    assert code == 0 and "Creating 1 new" in out
    assert [c["id"] for c in killed.all_channels() if c["name"] == "New2"] == [kept]
    assert {8, 9} <= {c["number"] for c in killed.all_channels()}


def test_finished_channel_whose_number_is_someone_elses_now_is_not_counted(app, killed):
    _delete_by_hand(killed, "New1")
    killed.existing_channels += [{"id": "t-8", "number": 8, "name": "Mine"}]
    code, out = _surgical(app)
    assert code == 1 and "not created: #8 New1" in out
    assert "New1" not in _record(app)


def test_interrupted_deploy_waits_until_tunarr_can_be_read(app, killed):
    before = {p.name: p.read_bytes() for p in app.data.glob("*.json")}
    writes = len(killed.writes())
    killed.broken[("GET", "/api/channels")] = 500
    code, out = _surgical(app)
    assert code == 1 and "could not read Tunarr's channel list" in out
    assert {p.name: p.read_bytes() for p in app.data.glob("*.json")} == before
    assert len(killed.writes()) == writes
    killed.broken.clear()
    _converges(app, killed)


@pytest.fixture
def full_disk(app, monkeypatch):
    """channels.json can't be saved until the returned function is called."""
    real = app.pr.json.dump
    full = [True]

    def dump(obj, f, **k):
        if full and "channels.json" in str(getattr(f, "name", "")):
            f.write("{")
            raise OSError("disk full")
        return real(obj, f, **k)
    monkeypatch.setattr(app.pr.json, "dump", dump)
    return full.clear


def test_failed_save_of_an_interrupted_deploy_keeps_what_it_left(app, killed, full_disk):
    before = {p.name: p.read_bytes() for p in app.data.glob("*.json")}
    code, out = _surgical(app)
    assert code == 1 and "disk full" in out
    assert {p.name: p.read_bytes() for p in app.data.glob("*.json")} == before
    full_disk()
    _converges(app, killed)


def test_failed_save_after_a_whole_deploy_converges_on_retry(app, edit, full_disk):
    code, out = _surgical(app)
    assert code == 1 and "could not save channels.json: disk full" in out
    full_disk()
    _converges(app, edit)


def test_kill_then_nuke_then_edit_matches_tunarr(app, killed):
    draft = app.read("channels.draft.json")["channels"]
    assert _nuke(app, [_ch(1, "Solo")]) == 0
    assert _names(killed) == {"Solo"}
    app.write("channels.draft.json", {"channels": draft})
    code, out = _surgical(app)
    assert code == 0, out
    assert _numbers(_record(app).values()) == _numbers(killed.all_channels())
    assert {"New1", "New2"} <= set(_record(app))


def test_nuke_that_changes_nothing_keeps_what_a_killed_edit_left(app, killed):
    draft = app.read("channels.draft.json")
    killed.broken[("GET", "/api/channels")] = 500
    assert _nuke(app, [_ch(1, "Solo")]) == 1
    killed.broken.clear()
    app.write("channels.draft.json", draft)
    _converges(app, killed)


def test_edit_deploy_that_never_starts_writes_nothing(app, edit, monkeypatch):
    before = {p.name: p.read_bytes() for p in app.data.glob("*.json")}

    def boom(url):
        raise channel_engine.ChannelEngineError("Tunarr is down")
    monkeypatch.setattr(channel_engine, "build_library_index", boom)
    assert _surgical(app)[0] == 1
    assert {p.name: p.read_bytes() for p in app.data.glob("*.json")} == before


def _two_at_once(app):
    async def one():
        body = (await app.pr.run_surgical_deploy()).body_iterator
        return [json.loads(c[6:]) async for c in body]

    async def both():
        return await asyncio.gather(one(), one())
    return asyncio.run(both())


def test_second_surgical_request_has_nothing_left_to_do(app, edit, lock):
    first, second = _two_at_once(app)
    assert first[-1]["returncode"] == 0
    assert [e["type"] for e in second].count("done") == 1 and second[-1]["returncode"] == 1
    assert any("nothing left to deploy" in e.get("text", "") for e in second)
    assert _numbers(_record(app).values()) == FINAL == _numbers(edit.all_channels())


def test_second_surgical_request_works_from_what_the_first_left(app, edit, lock):
    """The first fails one create; the second must not try the rest again."""
    seen = []
    real = edit._channel_step

    def step(step, name, path, action):
        seen.append((step, name))
        if seen.count(("program", "New1")) == 2:
            edit.broken_channels = {}
        return real(step, name, path, action)
    edit._channel_step = step
    edit.broken_channels = {("program", "New1"): 400}
    first, second = _two_at_once(app)
    assert (first[-1]["returncode"], second[-1]["returncode"]) == (1, 0)
    assert seen.count(("create", "New2")) == 1 and seen.count(("create", "New1")) == 2
    assert _numbers(_record(app).values()) == FINAL == _numbers(edit.all_channels())


def _die_at(monkeypatch, name, programmed=False):
    """create.py is killed on this channel: made in Tunarr, maybe programmed, not finished."""
    import create
    real = channel_engine.program_channel

    def program(url, cid, channel_name, *a, **k):
        if channel_name != name or programmed:
            result = real(url, cid, channel_name, *a, **k)
        if channel_name == name:
            raise RuntimeError("killed")
        return result
    monkeypatch.setattr(create, "program_channel", program)
    return lambda: monkeypatch.setattr(create, "program_channel", real)


@pytest.mark.parametrize("programmed", [False, True])
def test_surgical_when_create_py_dies_part_way(app, edit, monkeypatch, programmed):
    revive = _die_at(monkeypatch, "New2", programmed)
    done, out = _surgical_done(app)
    assert done["returncode"] == 1 and "partial" not in done
    assert "not created: #9 New2" in out and "Cleared the unfinished channel #9 New2" in out
    assert _numbers(_record(app).values()) == {"Up1": 1, "Up2": 2, "Hand": 5, "New1": 8}
    assert "New2" not in _names(edit) | _show_owners(edit)
    revive()
    _converges(app, edit)


def test_surgical_when_create_py_dies_after_a_failed_create_is_not_partial(app, edit, monkeypatch):
    """Nothing created and one failed, as when every create failed, but New2 never got its turn."""
    _die_at(monkeypatch, "New2")
    edit.broken_channels = {("program", "New1"): 400}
    done, out = _surgical_done(app)
    assert "✓ Updated #1" in out and "FAIL #8 New1" in out and "killed" in out
    assert done["returncode"] == 1 and "partial" not in done


def test_surgical_when_create_py_dies_after_the_last_channel_is_not_partial(app, edit, monkeypatch):
    """Every channel is accounted for, but a clean finish with one created would have exited 3."""
    import create

    def boom(channels):
        raise RuntimeError("died in the summary")
    monkeypatch.setattr(create, "_named", boom)
    edit.broken_channels = {("program", "New2"): 400}
    done, out = _surgical_done(app)
    assert "Created #8 New1" in out and "FAIL #9 New2" in out and "died in the summary" in out
    assert done["returncode"] == 1 and "partial" not in done


def test_unfinished_channel_that_cannot_be_removed_is_reported(app, edit, monkeypatch):
    revive = _die_at(monkeypatch, "New2")
    edit.broken_channels = {("delete", "New2"): 500}
    code, out = _surgical(app)
    assert code == 1 and "Could not remove the unfinished channel #9 New2" in out
    cid = next(c["id"] for c in edit.all_channels() if c["name"] == "New2")
    edit.custom_shows["left"] = {"name": channel_engine.custom_show_name("New2", cid), "programs": []}
    revive()
    _converges(app, edit)      # it's empty and ours by name and number, so it is used
    assert "left" not in edit.custom_shows


def test_create_without_an_answer_carries_on_with_the_channel_tunarr_made(app, edit):
    edit.broken_channels = {("create", "New1"): None}
    code, out = _surgical(app)
    assert code == 0 and "Tunarr did make #8 New1" in out
    assert _numbers(_record(app).values()) == FINAL == _numbers(edit.all_channels())
    assert _show_owners(edit) == {"Up1", "Up2", "New1", "New2"}


def test_create_without_an_answer_and_without_a_channel_is_a_failure(app, edit):
    edit.broken_channels = {("create", "New1"): 502}
    code, out = _surgical(app)
    assert code == 1 and "not created: #8 New1" in out
    _converges(app, edit)


@pytest.mark.parametrize("name,programming,list_fails", [
    pytest.param("A", programming_payload(["x"]), False, id="has_programs"),
    pytest.param("A", {"programs": {}, "lineup": [{"type": "redirect"}]}, False, id="has_a_lineup"),
    pytest.param("Other", None, False, id="other_name"),
    pytest.param("A", None, True, id="lookup_failed"),
    pytest.param("A", {"odd": 1}, False, id="odd_reply"),
])
def test_a_channel_that_is_not_clearly_ours_is_left_alone(run, tmp_path, name, programming, list_fails):
    """Tunarr answers a taken number with a 500, so this is what every clash looks like."""
    w = World(existing_channels=[{"id": "t-1", "number": 1, "name": name}],
              programming={"t-1": programming} if programming else None)
    if list_fails:
        w.broken[("GET", "/api/channels")] = 500
    code, failed = _create(run, tmp_path, w, [_ch(1, "A"), _ch(2, "B")], "--no-delete")
    assert (code, failed) == (EXIT_PARTIAL, [{"number": 1, "name": "A"}])
    assert not [r for r in w.writes() if "t-1" in r["url"]]
    assert _names(w) == {name, "B"}


@pytest.mark.parametrize("code,looks", [(400, 0), (429, 0), (408, 1), (500, 1)])
def test_only_an_uncertain_create_is_looked_up(run, tmp_path, code, looks):
    w = World()
    w.broken_channels = {("create", "A"): code}
    _create(run, tmp_path, w, [_ch(1, "A")], "--no-delete")
    assert len([r for r in w.requests if r["method"] == "GET" and r["url"].endswith("/api/channels")]) == looks


# ── Nuke that dies or can't wipe ───────────────────────────────────────────────

@pytest.fixture
def old(app):
    """Two old channels, one of them hand-made, and one protected."""
    app.write("channels.json", {"channels": [_ch(1, "Old1"), _ch(2, "Old2"), _ch(9, "Kept")]})
    app.write("planner_state.json", {"managed_names": ["Old1"]})
    return app.use(World(existing_channels=[
        {"id": "t-1", "number": 1, "name": "Old1"}, {"id": "t-2", "number": 2, "name": "Old2"},
        {"id": "t-9", "number": 9, "name": "Kept"}]))


def test_nuke_that_dies_part_way_records_what_it_finished(app, old, monkeypatch):
    draft = [_ch(11, "A"), _ch(12, "B"), _ch(13, "C")]
    revive = _die_at(monkeypatch, "B", programmed=True)
    done = _nuke_done(app, draft, protected=[9])
    assert done["returncode"] == 1 and "partial" not in done      # though A was created
    assert set(_record(app)) == {"A", "Kept"} == _names(old)
    assert _show_owners(old) == {"A"}
    assert app.read("planner_state.json")["managed_names"] == ["A"]
    assert app.read("channels.draft.json")["channels"] == draft
    revive()
    assert _nuke(app, draft, protected=[9]) == 0
    assert set(_record(app)) == {"A", "B", "C", "Kept"} == _names(old)


def test_nuke_that_dies_during_the_wipe_keeps_what_is_left(app, old, monkeypatch):
    import create
    monkeypatch.setattr(create.time, "sleep", lambda s: 1 / 0)      # after the first delete
    assert _nuke(app, [_ch(11, "A")], protected=[9]) == 1
    assert set(_record(app)) == {"Old2", "Kept"} == _names(old)


def test_nuke_reports_and_keeps_a_channel_tunarr_would_not_delete(app, old):
    old.broken_channels = {("delete", "Old1"): 500, ("delete", "Old2"): 500}
    app.write("channels.draft.json", {})
    done = _nuke_done(app, [_ch(1, "A"), _ch(12, "B")], protected=[9])
    assert done["partial"] is True
    assert done["failed"] == [{"number": 1, "name": "A"}, {"number": 1, "name": "Old1"},
                              {"number": 2, "name": "Old2"}]
    assert _numbers(_record(app).values()) == {"Old1": 1, "Old2": 2, "Kept": 9, "B": 12}
    assert app.read("planner_state.json")["managed_names"] == ["B", "Old1"]     # Old2 never was


def test_create_py_names_what_it_could_not_delete(run, tmp_path, capsys):
    w = World(existing_channels=[{"id": "t-1", "number": 1, "name": "Old1"}])
    w.broken_channels = {("delete", "Old1"): 500}
    assert _create(run, tmp_path, w, [_ch(2, "A")]) == (EXIT_PARTIAL, [])
    assert "Done: 1 created, 0 skipped\nNot deleted (1): #1 Old1\n" in capsys.readouterr().out


def test_nuke_that_cannot_list_channels_changes_nothing(app, old):
    old.broken[("GET", "/api/channels")] = 500
    before = app.read("channels.json")
    assert _nuke(app, [_ch(11, "A")]) == 1
    assert old.writes() == [] and app.read("channels.json") == before


def test_unwritable_result_does_not_stop_the_run(run, tmp_path, monkeypatch):
    """And an out-of-date one is not left behind to be believed."""
    import create
    real, calls = create.os.replace, []

    def replace(*a):
        calls.append(a)
        if len(calls) > 1:
            raise OSError("disk full")
        return real(*a)
    monkeypatch.setattr(create.os, "replace", replace)
    w = World()
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [_ch(1, "A"), _ch(2, "B")]}))
    run(create, ["--result", "r.json"], w)
    assert _names(w) == {"A", "B"} and len(calls) == 4
    assert not (tmp_path / "r.json").exists()


def test_probe_writes_no_result(run, tmp_path):
    import create
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [_ch(1, "A", "Nope")]}))
    run(create, ["--probe", "--result", "r.json"], World())
    assert not (tmp_path / "r.json").exists()


# ── After the deploy: the CLI, and channel art ─────────────────────────────────

@pytest.mark.parametrize("workflow", ["workflow_ai", "workflow_no_ai", "workflow_collections"])
@pytest.mark.parametrize("code,carries_on", [(0, True), (EXIT_PARTIAL, True), (1, False)])
def test_cli_offers_art_and_sync_after_a_partial_deploy(tmp_path, monkeypatch, capsys, workflow, code, carries_on):
    import types

    import programmarr
    (tmp_path / "PROMPT.md").write_text("x")
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [_ch(1, "A")]}))
    ran = []

    def fake_run(cmd):
        ran.append(cmd[0])
        deploying = cmd[0] == "create.py" and "--probe" not in cmd
        return types.SimpleNamespace(returncode=code if deploying else 0)
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(tmp_path))
    monkeypatch.setattr(programmarr, "run", fake_run)
    monkeypatch.setattr(programmarr, "fetch_tunarr_channels", lambda: None)
    monkeypatch.setattr(programmarr, "ask_yn", lambda *a, **k: True)
    monkeypatch.setattr("builtins.input", lambda *a: "")
    monkeypatch.setattr(channel_engine, "api", FakeTunarr([PLEX]).api)
    getattr(programmarr, workflow)()
    after = ran[len(ran) - ran[::-1].index("create.py"):]
    assert after == (["fetch_images.py", "sync_plex.py"] if carries_on else [])
    out = capsys.readouterr().out
    assert ("Some channels failed" in out) == (code == EXIT_PARTIAL)
    assert ("Channels deployed." in out) == (code == 0)


def test_art_leaves_a_different_channel_on_our_number_alone(run, tmp_path, monkeypatch, capsys):
    import fetch_images
    in_tunarr = {1: {"id": "t-1", "number": 1, "name": "Somebody Else's"},
                 2: {"id": "t-2", "number": 2, "name": " mINE "},
                 3: {"id": "t-3", "number": 3, "name": "Renamed"}}
    monkeypatch.setattr(fetch_images, "get_tunarr_channels", lambda url: in_tunarr)
    monkeypatch.setattr(fetch_images.icon_engine, "upload_image_to_tunarr", lambda *a: "http://x/badge.png")
    done = []
    monkeypatch.setattr(fetch_images.icon_engine, "set_tunarr_channel_icon",
                        lambda url, ch, icon: done.append(ch["id"]) or True)
    record = tmp_path / "channels.json"
    record.write_text(json.dumps({"channels": [
        _ch(1, "A"), _ch(2, "Mine"), _ch(3, "Pinned", icon={"pinned": True})]}))
    before = record.read_bytes()
    run(fetch_images, ["--apply"], World())
    assert done == ["t-2"] and record.read_bytes() == before
    out = capsys.readouterr().out
    assert "SKIP #1 A — that number is 'Somebody Else's' in Tunarr, left alone" in out
    assert "1 badges, 1 pinned (skipped), 0 not in Tunarr, 1 with a different channel at that number" in out
