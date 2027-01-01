"""test_server_split_failures.py — a deploy for one server that fails or is cut off never
costs the other server its channels (#36 meets #49).

Runs the real routes and create.py against the fake Tunarr (plex_world.py), here with a
Jellyfin source next to the Plex one. Most tests run both ways round.
"""

import asyncio
import json

import pytest

import channel_engine
from create import EXIT_PARTIAL
from plex_world import PlexServer, World
from test_channel_server_resolve import JELLY, PLEX, FakeTunarr
from test_deploy_failures import _ch, _die_at, _names, _numbers, _surgical_done, lock  # noqa: F401 (fixture)

PLANNER = {"plex": "planner_state.json", "jellyfin": "planner_state.jellyfin.json"}
OTHER = {"plex": "jellyfin", "jellyfin": "plex"}
SIDECAR = "channels.kept.json"
both_ways = pytest.mark.parametrize("server", ["plex", "jellyfin"])


class _Jellyfin(PlexServer):
    def media_source(self, extra_libs=()):
        return {**super().media_source(extra_libs), "type": "jellyfin"}


def _world(**kw):
    w = World(**kw)
    jf = _Jellyfin("Jellyfin", "http://jf.test:8096", "none", "src-jf", "jf", 2)
    for title, year in (("Die Hard", 1988), ("Aliens", 1986)):      # both are on Plex too
        jf.add_movie(title, year, "R", ["Action"], [], "", [], 0)
    w.servers.append(jf)
    return w


def _on(server, number, name, *content, **extra):
    return _ch(number, name, *content, **extra, **({"server": server} if server != "plex" else {}))


def _in_tunarr(*channels):
    return [{"id": f"t-{c['number']}", "number": c["number"], "name": c["name"]} for c in channels]


@pytest.fixture
def two(app, lock):  # noqa: F811
    app.config({"jellyfin_url": "http://jf.test:8096", "jellyfin_api_key": "k"})
    return app


def _draft(app, server, channels):
    draft = {"channels": channels, **({"server": server} if server != "plex" else {})}
    app.write("channels.draft.json", draft)
    return draft


def _nuke(app, channels):
    return _nuke_events(app, channels)[-1]


def _nuke_events(app, channels):
    events = app.drain(asyncio.run(_ask_nuke(app, channels)))
    assert [e["type"] for e in events].count("done") == 1 and events[-1]["type"] == "done"
    return events


def _ask_nuke(app, channels):
    sels = [app.pr.DeploySelection(original_number=c["number"], deploy_number=c["number"], include=True)
            for c in channels]
    return app.pr.run_deploy_selective(app.pr.DeployRequest(selections=sels))


def _text(events):
    return "\n".join(e["text"] for e in events if e["type"] == "line")


def _saved(app):
    record = app.read("channels.json")
    assert "server" not in record           # the draft's run tag never gets here
    return record["channels"]


def _managed(app, server):
    return (app.read(PLANNER[server]) or {}).get("managed_names")


# ── Nuke ───────────────────────────────────────────────────────────────────────

@pytest.fixture
def nuke(two):
    """nuke(server): two old channels of `server`, two of the other one's (one parked in the
    sidecar), one of its own parked. Returns (world, the other's channels, the new lineup)."""
    def _make(server):
        other = OTHER[server]
        old = [_on(server, 1, "Old1"), _on(server, 2, "Old2")]
        theirs = [_on(other, 5, "Theirs"), _on(other, 6, "Parked")]
        two.write("channels.json", {"channels": [*old, theirs[0]]})
        two.write(SIDECAR, {"channels": [theirs[1], _on(server, 30, "Own Parked")]})
        two.write(PLANNER[server], {"picks": 1, "managed_names": ["Old1"]})
        two.write(PLANNER[other], {"managed_names": ["Theirs"]})
        lineup = [_on(server, 11, "A"), _on(server, 12, "B"), _on(server, 13, "C")]
        _draft(two, server, lineup)
        return two.use(_world(existing_channels=_in_tunarr(*old, *theirs))), theirs, lineup
    return _make


def _check_nuke_kept_theirs(app, world, server, theirs):
    assert [c for c in _saved(app) if channel_engine.channel_server(c) != server] == theirs
    assert {"Theirs", "Parked"} <= _names(world)
    assert app.read(PLANNER[OTHER[server]]) == {"managed_names": ["Theirs"]}


@both_ways
def test_partly_failed_nuke_keeps_the_other_servers_channels(two, nuke, server):
    w, theirs, lineup = nuke(server)
    draft = two.read("channels.draft.json")
    w.broken_channels = {("program", "A"): 400, ("delete", "Old1"): 500, ("delete", "Old2"): 500}
    done = _nuke(two, lineup)
    assert done["returncode"] == EXIT_PARTIAL and done["partial"] is True
    assert [c["name"] for c in done["failed"]] == ["A", "Old1", "Old2"]
    _check_nuke_kept_theirs(two, w, server, theirs)
    assert _numbers(_saved(two)) == {"Old1": 1, "Old2": 2, "Theirs": 5, "Parked": 6, "B": 12, "C": 13}
    assert two.read(PLANNER[server]) == {"picks": 1, "managed_names": ["B", "C", "Old1"]}
    # The other server's parked channel is back in the record; ours isn't superseded yet.
    assert [c["name"] for c in two.read(SIDECAR)["channels"]] == ["Own Parked"]
    assert two.read("channels.draft.json") == draft      # its server tag too

    w.broken_channels = {}      # trying again
    assert _nuke(two, lineup)["returncode"] == 0
    _check_nuke_kept_theirs(two, w, server, theirs)
    assert _numbers(_saved(two)) == {"Theirs": 5, "Parked": 6, "A": 11, "B": 12, "C": 13}
    assert _numbers(_saved(two)) == _numbers(w.all_channels())
    assert two.read(SIDECAR) is None and two.read("channels.draft.json") is None


@both_ways
def test_nuke_that_dies_part_way_keeps_the_other_servers_channels(two, nuke, monkeypatch, server):
    w, theirs, lineup = nuke(server)
    revive = _die_at(monkeypatch, "B", programmed=True)
    done = _nuke(two, lineup)
    assert done["returncode"] == 1 and "partial" not in done
    _check_nuke_kept_theirs(two, w, server, theirs)
    assert _numbers(_saved(two)) == {"Theirs": 5, "Parked": 6, "A": 11} == _numbers(w.all_channels())
    assert _managed(two, server) == ["A"]
    assert [c["name"] for c in two.read(SIDECAR)["channels"]] == ["Own Parked"]
    revive()
    assert _nuke(two, lineup)["returncode"] == 0
    _check_nuke_kept_theirs(two, w, server, theirs)


@both_ways
def test_nuke_that_dies_during_the_wipe_keeps_both_servers_channels(two, nuke, monkeypatch, server):
    import create
    w, theirs, lineup = nuke(server)
    monkeypatch.setattr(create.time, "sleep", lambda s: 1 / 0)      # after the first delete
    assert _nuke(two, lineup)["returncode"] == 1
    _check_nuke_kept_theirs(two, w, server, theirs)
    assert _numbers(_saved(two)) == {"Old2": 2, "Theirs": 5, "Parked": 6} == _numbers(w.all_channels())
    assert [c["name"] for c in two.read(SIDECAR)["channels"]] == ["Own Parked"]


def test_nuke_without_a_jellyfin_source_deletes_and_records_nothing(two, nuke):
    w, _, lineup = nuke("jellyfin")
    w.servers.pop()
    before = {p.name: p.read_bytes() for p in two.data.glob("*.json")}
    done = _nuke(two, lineup)
    assert done["returncode"] == 1 and w.writes() == []
    after = {p.name: p.read_bytes() for p in two.data.glob("*.json") if p.name != "deploy_temp.json"}
    assert after == before


# ── Add/Edit ───────────────────────────────────────────────────────────────────

@pytest.fixture
def edit(two):
    """edit(server): an Add/Edit for `server` with an update, a delete and two creates, next
    to the other server's channels: a same-named one, and one parked in the sidecar."""
    def _make(server):
        other = OTHER[server]
        mine = [_on(server, 1, "Up"), _on(server, 2, "Del")]
        theirs = [_on(other, 5, "Up"), _on(other, 6, "Parked")]
        two.write("channels.json", {"channels": [*mine, theirs[0]]})
        two.write(SIDECAR, {"channels": [theirs[1], _on(server, 30, "Own Parked")]})
        two.write(PLANNER[server], {"picks": 1, "managed_names": ["Up", "Del"]})
        two.write(PLANNER[other], {"managed_names": ["Up"]})
        _draft(two, server, [_on(server, 7, "Up", "Aliens"), _on(server, 8, "New1"), _on(server, 9, "New2")])
        return two.use(_world(existing_channels=_in_tunarr(*mine, *theirs))), theirs
    return _make


def _check_edit_kept_theirs(app, world, server, theirs):
    assert [c for c in _saved(app) if channel_engine.channel_server(c) != server] == theirs
    assert {"t-5", "t-6"} <= {c["id"] for c in world.all_channels()}
    assert not [r for r in world.writes() if "t-5" in r["url"] or "t-6" in r["url"]]
    assert app.read(PLANNER[OTHER[server]]) == {"managed_names": ["Up"]}
    assert [c["name"] for c in app.read(SIDECAR)["channels"]] == ["Own Parked"]


def _mine(app, server):
    return {c["name"]: c["number"] for c in _saved(app) if channel_engine.channel_server(c) == server}


@both_ways
def test_partly_failed_edit_keeps_the_other_servers_channels(two, edit, server):
    w, theirs = edit(server)
    draft = two.read("channels.draft.json")
    w.broken_channels = {("delete", "Del"): 500, ("program", "New1"): 400}
    done, out = _surgical_done(two)
    assert done["returncode"] == 1 and done["partial"] is True
    assert "Keeping 2 " in out and "2 create, 1 delete, 1 update" in out
    _check_edit_kept_theirs(two, w, server, theirs)
    assert _mine(two, server) == {"Up": 1, "Del": 2, "New2": 9}
    assert two.read(PLANNER[server]) == {"picks": 1, "managed_names": ["Up", "New2", "Del"]}
    assert two.read("channels.draft.json") == draft

    w.broken_channels = {}
    assert _surgical_done(two)[0]["returncode"] == 0
    _check_edit_kept_theirs(two, w, server, theirs)
    assert _mine(two, server) == {"Up": 1, "New1": 8, "New2": 9}
    assert _managed(two, server) == ["Up", "New1", "New2"]


@both_ways
def test_edit_that_stops_with_an_error_keeps_the_other_servers_channels(two, edit, monkeypatch, server):
    def boom(url):
        raise RuntimeError("odd")
    w, theirs = edit(server)
    monkeypatch.setattr(channel_engine, "sweep_custom_shows", boom)
    done, out = _surgical_done(two)
    assert done["returncode"] == 1 and "Deploy stopped: odd" in out
    _check_edit_kept_theirs(two, w, server, theirs)


@both_ways
def test_edit_cut_off_by_a_shutdown_keeps_the_other_servers_channels(two, edit, monkeypatch, server):
    w, theirs = edit(server)
    real = two.pr._stream

    async def never_ends(*a):
        async for chunk in real(*a):
            if '"done"' in chunk:
                await asyncio.Event().wait()
            yield chunk
    monkeypatch.setattr(two.pr, "_stream", never_ends)

    async def go():
        async for chunk in (await two.pr.run_surgical_deploy()).body_iterator:
            if "Done: 2 created" in chunk:
                break
        await asyncio.sleep(0)
        task, = two.pr._running_deploys
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
    asyncio.run(go())
    _check_edit_kept_theirs(two, w, server, theirs)
    assert _mine(two, server) == {"Up": 1, "New1": 8, "New2": 9}


# ── An interrupted Add/Edit, then a deploy for the other server ────────────────

@pytest.fixture
def killed(two, monkeypatch):
    """killed(server): the app was killed during an Add/Edit for `server`: New1 is made, New2
    half made, nothing recorded. Then a lineup for the other server replaced its draft."""
    def _make(server, next_number=20):
        other = OTHER[server]
        mine, theirs = _on(server, 1, "Mine"), _on(other, 5, "Theirs")
        two.write("channels.json", {"channels": [mine, theirs]})
        two.write(PLANNER[server], {"picks": 1, "managed_names": ["Mine"]})
        two.write(PLANNER[other], {"managed_names": ["Theirs"]})
        lost = _draft(two, server, [_on(server, 7, "Mine"), _on(server, 8, "New1"), _on(server, 9, "New2")])
        w = two.use(_world(existing_channels=_in_tunarr(mine, theirs)))
        revive = _die_at(monkeypatch, "New2", programmed=True)
        real, files = two.pr._stream, {}

        async def hangs(*a):
            async for chunk in real(*a):
                if '"done"' in chunk:
                    files.update({p: p.read_bytes() for p in two.data.glob("*.json")})
                    await asyncio.Event().wait()
                yield chunk
        monkeypatch.setattr(two.pr, "_stream", hangs)

        async def go():
            async for chunk in (await two.pr.run_surgical_deploy()).body_iterator:
                if "killed" in chunk:
                    break
            while not files:
                await asyncio.sleep(0)
        asyncio.run(go())
        for p, data in files.items():
            p.write_bytes(data)
        monkeypatch.setattr(two.pr, "_stream", real)
        revive()
        assert "New1" not in _numbers(_saved(two)) and {"New1", "New2"} <= _names(w)
        two.lineup = [_on(other, 5, "Theirs"), _on(other, next_number, "Next")]
        _draft(two, other, two.lineup)
        return w, lost
    return _make


def _check_recorded_for_its_own_server(app, world, server):
    assert [c for c in _saved(app) if c["name"] == "New1"] == [_on(server, 8, "New1")]
    assert app.read(PLANNER[server]) == {"picks": 1, "managed_names": ["Mine", "New1"]}
    assert "New1" not in _managed(app, OTHER[server])
    assert "New1" in _names(world) and "New2" not in _names(world)
    assert app.read("surgical_result.json") is None and app.read("surgical_create_temp.json") is None


@both_ways
def test_edit_for_the_other_server_records_what_a_killed_one_made(two, killed, server):
    w, lost = killed(server)
    made = next(c["id"] for c in w.all_channels() if c["name"] == "New1")
    done, out = _surgical_done(two)
    assert done["returncode"] == 0, out
    assert "Cleared the unfinished channel #9 New2" in out and "Saved 1 " in out
    _check_recorded_for_its_own_server(two, w, server)
    assert _managed(two, OTHER[server]) == ["Theirs", "Next"]
    assert _numbers(_saved(two)) == {"Mine": 1, "Theirs": 5, "New1": 8, "Next": 20} == _numbers(w.all_channels())

    two.write("channels.draft.json", lost)      # the killed deploy's own lineup, built again
    done, out = _surgical_done(two)
    assert done["returncode"] == 0 and "1 create, 0 delete, 0 update, 2 unchanged" in out
    assert _mine(two, server) == {"Mine": 1, "New1": 8, "New2": 9}
    assert made in {c["id"] for c in w.all_channels()}
    assert _mine(two, OTHER[server]) == {"Theirs": 5, "Next": 20}


@both_ways
def test_nuke_for_the_other_server_keeps_what_a_killed_edit_made(two, killed, server):
    w, _ = killed(server)
    lineup = two.lineup[1:]
    assert _nuke(two, lineup)["returncode"] == 0
    _check_recorded_for_its_own_server(two, w, server)
    assert _numbers(_saved(two)) == {"Mine": 1, "New1": 8, "Next": 20} == _numbers(w.all_channels())


@both_ways
def test_a_failed_deploy_for_the_other_server_still_keeps_them(two, killed, server):
    w, _ = killed(server)
    w.broken_channels = {("program", "Next"): 400}
    assert _surgical_done(two)[0]["returncode"] == 1
    _check_recorded_for_its_own_server(two, w, server)


def test_a_lineup_on_a_number_the_killed_deploy_used_is_refused(two, killed):
    """The clash only shows once those channels are recorded."""
    w, _ = killed("jellyfin", next_number=8)
    done, out = _surgical_done(two)
    assert done["returncode"] == 1 and "Deploy stopped: Channel number(s) #8 already belong" in out
    _check_recorded_for_its_own_server(two, w, "jellyfin")
    assert "Next" not in _names(w) and two.read("channels.draft.json")

    w, _ = killed("jellyfin", next_number=8)
    events = _nuke_events(two, two.lineup[1:])
    assert events[-1]["returncode"] == 1
    assert "Saved 1 Jellyfin" in _text(events) and "Deploy stopped: Channel number(s) #8" in _text(events)
    _check_recorded_for_its_own_server(two, w, "jellyfin")
    assert "Next" not in _names(w) and "Mine" in _names(w) and two.read("channels.draft.json")


@both_ways
def test_nothing_changes_while_tunarr_cannot_be_read(two, killed, server):
    w, _ = killed(server)
    before, writes = {p.name: p.read_bytes() for p in two.data.glob("*.json")}, len(w.writes())
    w.broken[("GET", "/api/channels")] = 500
    done, out = _surgical_done(two)
    assert done["returncode"] == 1 and "could not read Tunarr's channel list" in out
    events = _nuke_events(two, two.lineup[1:])
    assert events[-1]["returncode"] == 1 and "could not read Tunarr's channel list" in _text(events)
    assert {p.name: p.read_bytes() for p in two.data.glob("*.json")} == before
    assert len(w.writes()) == writes
    w.broken.clear()
    assert _surgical_done(two)[0]["returncode"] == 0
    _check_recorded_for_its_own_server(two, w, server)


def test_leftovers_that_are_not_that_deploys_channels_any_more_are_not_recorded(two, killed):
    """New1 was deleted by hand and its number taken by a Plex channel of the same name."""
    w, _ = killed("jellyfin")
    for cid in [i for i, c in w.created.items() if c["name"] == "New1"]:
        del w.created[cid]
    w.existing_channels += [{"id": "t-8", "number": 8, "name": "New1"}]
    record = two.read("channels.json")["channels"] + [_on("plex", 8, "New1")]
    two.write("channels.json", {"channels": record})
    assert _surgical_done(two)[0]["returncode"] == 0
    assert [c for c in _saved(two) if c["name"] == "New1"] == [_on("plex", 8, "New1")]
    assert _managed(two, "jellyfin") == ["Mine"]


def test_a_channel_deleted_by_hand_after_the_kill_is_not_recorded(two, killed):
    w, _ = killed("jellyfin")
    for cid in [i for i, c in w.created.items() if c["name"] == "New1"]:
        del w.created[cid]
    assert _surgical_done(two)[0]["returncode"] == 0
    assert "New1" not in _numbers(_saved(two)) and _managed(two, "jellyfin") == ["Mine"]


def test_a_number_the_other_server_holds_is_not_recorded_twice(two, killed):
    """Even while Tunarr has that deploy's channel there."""
    killed("jellyfin")
    held = _on("plex", 8, "Hand Made")
    two.write("channels.json", {"channels": [*two.read("channels.json")["channels"], held]})
    assert _surgical_done(two)[0]["returncode"] == 0
    assert [c for c in _saved(two) if c["number"] == 8] == [held]
    assert _managed(two, "jellyfin") == ["Mine"]


def test_a_newer_entry_for_the_same_channel_is_not_replaced(two, killed):
    w, _ = killed("jellyfin")
    newer = _on("jellyfin", 8, "New1", "Aliens")
    two.write("channels.json", {"channels": [*two.read("channels.json")["channels"], newer]})
    assert _surgical_done(two)[0]["returncode"] == 0
    assert [c for c in _saved(two) if c["name"] == "New1"] == [newer]


# ── A Nuke that has to wait for another deploy ─────────────────────────────────

def _overlap(app, monkeypatch, first, hold_at, second):
    """Start `first`, hold it inside create.py's stream at the `hold_at` event, ask for
    `second` and let it get as far as it can, then let the first go on. Returns both
    deploys' events. `first` and `second` make the request (second: after its set-up)."""
    real = app.pr._stream
    held = []

    async def go():
        reached, release = asyncio.Event(), asyncio.Event()

        async def stream(*a):
            holding, _ = not held, held.append(1)
            async for chunk in real(*a):
                if holding and f'"type": "{hold_at}"' in chunk:
                    reached.set()
                    await release.wait()
                yield chunk
        monkeypatch.setattr(app.pr, "_stream", stream)

        async def drain(request):
            return [json.loads(c[6:]) async for c in (await request).body_iterator]
        one = asyncio.create_task(drain(first()))
        await reached.wait()
        two_ = asyncio.create_task(drain(second()))
        for _ in range(20):         # plenty for it to reach the lock, or to run past it
            await asyncio.sleep(0.001)
        assert not two_.done()
        release.set()
        return await asyncio.gather(one, two_)
    try:
        return asyncio.run(go())
    finally:
        monkeypatch.setattr(app.pr, "_stream", real)


@both_ways
@pytest.mark.parametrize("hold_at", ["start", "done"])
def test_nuke_waiting_for_the_other_servers_edit_keeps_what_it_made(two, monkeypatch, server, hold_at):
    other = OTHER[server]
    old = _on(server, 1, "Old")
    two.write("channels.json", {"channels": [old]})
    w = two.use(_world(existing_channels=_in_tunarr(old)))
    _draft(two, other, [_on(other, 8, "New1"), _on(other, 9, "New2")])
    lineup = [_on(server, 20, "Next")]

    def ask():
        _draft(two, server, lineup)
        return _ask_nuke(two, lineup)
    edit, nuke = _overlap(two, monkeypatch, two.pr.run_surgical_deploy, hold_at, ask)
    assert (edit[-1]["returncode"], nuke[-1]["returncode"]) == (0, 0), _text(nuke)
    assert "Waiting for another deploy" in nuke[0]["text"]
    assert _numbers(_saved(two)) == {"New1": 8, "New2": 9, "Next": 20} == _numbers(w.all_channels())
    assert _mine(two, other) == {"New1": 8, "New2": 9}
    assert (_managed(two, other), _managed(two, server)) == (["New1", "New2"], ["Next"])
    assert "Cleared the unfinished" not in _text(nuke) and "Saved" not in _text(nuke)
    assert two.read("channels.draft.json") is None


@pytest.mark.parametrize("hold_at", ["start", "done"])
def test_nuke_waiting_for_another_nuke_does_not_mix_with_it(two, monkeypatch, hold_at):
    w = two.use(_world())
    a, b = [_on("plex", 1, "A")], [_on("plex", 2, "B1"), _on("plex", 3, "B2")]
    _draft(two, "plex", a)
    # What the first one saved, and that the second one's lineup is still there then.
    saved, real = [], two.pr._reconcile_channels_json

    def spy(*args):
        real(*args)
        saved.append((_numbers(_saved(two)), two.read("channels.draft.json")))
    monkeypatch.setattr(two.pr, "_reconcile_channels_json", spy)

    def ask():
        _draft(two, "plex", b)
        return _ask_nuke(two, b)
    first, second = _overlap(two, monkeypatch, lambda: _ask_nuke(two, a), hold_at, ask)
    assert (first[-1]["returncode"], second[-1]["returncode"]) == (0, 0), _text(second)
    assert saved == [({"A": 1}, {"channels": b}), ({"B1": 2, "B2": 3}, None)]
    assert _numbers(w.all_channels()) == {"B1": 2, "B2": 3}
    assert two.read("deploy_temp.json") is None and two.read("deploy_result.json") is None


@pytest.mark.parametrize("then,why", [
    (None, "another deploy already finished this lineup"),
    ("plex", "the lineup was changed while this deploy was waiting"),
])
def test_nuke_whose_draft_is_gone_or_replaced_while_waiting_is_refused(two, monkeypatch, then, why):
    w = two.use(_world())
    a = [_on("plex", 1, "A")]
    _draft(two, "plex", a)

    async def ask():
        response = await _ask_nuke(two, a)
        if then:
            _draft(two, then, [_on(then, 5, "Newer")])
        return response
    first, second = _overlap(two, monkeypatch, lambda: _ask_nuke(two, a), "done", ask)
    assert (first[-1]["returncode"], second[-1]["returncode"]) == (0, 1)
    assert "Deploy stopped" in _text(second) and why in _text(second)
    assert _numbers(_saved(two)) == {"A": 1} == _numbers(w.all_channels())
    assert two.read("channels.draft.json") == ({"channels": [_on("plex", 5, "Newer")]} if then else None)


# ── Movies ─────────────────────────────────────────────────────────────────────

def test_jellyfin_movies_play_from_a_custom_show_of_jellyfins_copies(two):
    """On create (Nuke and Add/Edit) and on an update in place."""
    w = two.use(_world())
    lineup = [_on("jellyfin", 1, "Nuked", "Die Hard", "Aliens")]
    _draft(two, "jellyfin", lineup)
    assert _nuke(two, lineup)["returncode"] == 0
    _draft(two, "jellyfin", [_on("jellyfin", 2, "Nuked", "Aliens"), _on("jellyfin", 3, "Added", "Die Hard")])
    done, out = _surgical_done(two)
    assert done["returncode"] == 0 and "✓ Updated #1 Nuked" in out

    jf = {p["program"]["title"]: p["id"] for p in w.servers[-1].tunarr_movies}
    for name, titles in (("Nuked", ["Aliens"]), ("Added", ["Die Hard"])):
        cid = next(c["id"] for c in w.all_channels() if c["name"] == name)
        slot, = w.programming[cid]["schedule"]["slots"]
        assert slot["type"] == "custom-show"
        show = w.custom_shows[slot["customShowId"]]
        assert show["name"] == channel_engine.custom_show_name(name, cid)
        assert [p["id"] for p in show["programs"]] == [jf[t] for t in titles]
    assert len(w.custom_shows) == 2         # the replaced one is gone


# ── The CLI ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("code,carries_on", [(0, True), (EXIT_PARTIAL, True), (1, False)])
def test_cli_deploy_next_to_another_servers_channels(tmp_path, monkeypatch, code, carries_on):
    """A partial deploy still counts as deployed, and the temp file goes however it ends."""
    import types

    import programmarr
    (tmp_path / "channels.json").write_text(json.dumps({"channels": [
        _on("plex", 1, "Mine"), _on("jellyfin", 5, "Theirs")]}))
    temp, ran = tmp_path / programmarr.CLI_DEPLOY_FILE, []

    def fake_run(cmd):
        ran.append(cmd)
        assert [c["name"] for c in json.loads(temp.read_text())["channels"]] == ["Mine"]
        return types.SimpleNamespace(returncode=0 if "--probe" in cmd else code)
    monkeypatch.setattr(programmarr, "SCRIPT_DIR", str(tmp_path))
    monkeypatch.setattr(programmarr, "run", fake_run)
    monkeypatch.setattr(programmarr, "ask_yn", lambda *a, **k: True)
    monkeypatch.setattr(channel_engine, "api", FakeTunarr([PLEX, JELLY]).api)
    assert programmarr.probe_and_deploy(server="plex") is carries_on
    assert ran[1] == ["create.py", "--json", programmarr.CLI_DEPLOY_FILE, "--protect", "5"]
    assert not temp.exists()
