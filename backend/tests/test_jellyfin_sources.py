"""test_jellyfin_sources.py — reading Jellyfin sources from Tunarr (#36, PR 2).

Tunarr indexes Jellyfin libraries in the same shape as Plex ones, so the library scan
reads either. Every index holds ONE server's copies: a channel never borrows the other
server's. Plex-only setups must behave exactly as before.
"""

import copy
import json
import pickle

import pytest
from fastapi import HTTPException

import channel_engine
from routers import config_router as cr


# ── a fake Tunarr serving typed sources through the real get_*_sources ───────────

def _ident(**kw):
    return [{"type": k, "id": v} for k, v in kw.items() if v]


def _movie(title, tunarr, src, **ids):
    return {"id": tunarr, "program": {"title": title, "year": 2000, "mediaSourceId": src,
                                      "identifiers": _ident(**ids)}}


def _episode(show, uuid, src, n=1, **ids):
    return {"id": f"{uuid}-{n}", "program": {
        "title": f"{show} E{n}",
        "show": {"uuid": uuid, "title": show, "year": 1990, "mediaSourceId": src,
                 "identifiers": _ident(**ids)}}}


def _source(kind, name, libs):
    src = {"name": name, "libraries": [
        {"id": lid, "name": lid, "mediaType": mt, "enabled": True} for lid, mt in libs]}
    if kind:
        src["type"] = kind
    return src


PLEX = _source("plex", "My Plex", [("pm", "movies"), ("pt", "shows")])
JELLY = _source("jellyfin", "My Jellyfin", [("jm", "movies"), ("jt", "shows")])
PROGRAMS = {
    "pm": [_movie("Heat", "p-heat", "plexsrc", tmdb="949", imdb="tt0113277", plex="11")],
    "pt": [_episode("Cheers", "p-cheers", "plexsrc", tmdb="4471", imdb="tt0083399", plex="22")],
    "jm": [_movie("Heat", "j-heat", "jfsrc", tmdb="949", imdb="tt0113277", jellyfin="aa"),
           _movie("Alien", "j-alien", "jfsrc", tmdb="348", imdb="tt0078748", jellyfin="bb")],
    "jt": [_episode("Frasier", "j-frasier", "jfsrc", tmdb="3452", imdb="tt0106004", jellyfin="cc")],
}


@pytest.fixture
def tunarr(monkeypatch):
    """Call tunarr(sources) to serve those sources; returns the list of paths asked for."""
    def _serve(sources):
        calls = []

        def fake_api(url, method, path, body=None, timeout=60):
            calls.append(path)
            if path == "/api/media-sources":
                return sources
            if path == "/api/version":
                return None
            lid = path.split("/media-libraries/")[1].split("/")[0]
            return PROGRAMS[lid]
        monkeypatch.setattr(channel_engine, "api", fake_api)
        return calls
    return _serve


def _libs_read(calls):
    return {p.split("/media-libraries/")[1].split("/")[0] for p in calls if "/media-libraries/" in p}


# ── which sources get read ────────────────────────────────────────────────────────

def test_no_server_means_plex_even_on_a_jellyfin_only_tunarr(tunarr):
    """A channel with no server is a Plex channel: it never gets Jellyfin copies. The
    error is the one a Plex run always got for a Tunarr with no Plex source."""
    calls = tunarr([JELLY])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t")
    assert str(e.value).startswith(
        "Programmarr currently requires a Plex-backed Tunarr source. Found: jellyfin.")
    assert not _libs_read(calls)


def test_jellyfin_only_tunarr_scoped_to_jellyfin(tunarr):
    tunarr([JELLY])
    index = channel_engine.build_library_index("http://t", server="jellyfin")
    movie_map, show_map = index
    assert set(movie_map) == {"heat", "alien"} and set(show_map) == {"frasier"}
    assert channel_engine.library_server(index) == "jellyfin"


def test_unsupported_source_is_named(tunarr):
    tunarr([_source("emby", "Emby", [("pm", "movies")])])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t")
    assert "Found: emby" in str(e.value)


# ── /api/media-sources is asked no more often than before Jellyfin support ─────────

# Before Jellyfin support, a Plex run asked once when Tunarr had a Plex source, and
# twice when it didn't (once for the sources, once more to build the error).
CALLS_ON_SUCCESS, CALLS_ON_FAILURE = 1, 2

# The errors a Plex run got before Jellyfin support (_endpoint_status answering
# nothing, no Tunarr auth set, no /api/version).
UNREACHABLE = ("Could not read media sources from Tunarr — check that tunarr_url is "
               "correct and Tunarr is reachable (and that Tunarr basic auth, if you "
               "enabled it, is configured in Programmarr's settings).")
NO_SOURCES = ("Tunarr has no media sources configured. Add your Plex server in "
              "Tunarr first (Settings -> Media Sources), then run Programmarr.")
# Only its last sentence ("Jellyfin/Emby support is not implemented yet.") changed.
ONLY_JELLYFIN = ("Programmarr currently requires a Plex-backed Tunarr source. "
                 "Found: jellyfin. Emby and local-folder sources are not supported.")


def _failing_run(monkeypatch, answer, **kw):
    """(media-sources call count, error text) for a run that can't find its sources."""
    calls = []

    def fake_api(url, method, path, body=None, timeout=60):
        calls.append(path)
        return answer if path == "/api/media-sources" else None
    monkeypatch.setattr(channel_engine, "api", fake_api)
    monkeypatch.setattr(channel_engine, "_endpoint_status", lambda u, p, timeout=10: None)
    # No Tunarr auth for this run; monkeypatch puts back whatever was set before.
    monkeypatch.setattr(channel_engine, "_TUNARR_AUTH", None)
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t", **kw)
    return calls.count("/api/media-sources"), str(e.value)


@pytest.mark.parametrize("server", [None, "plex", "jellyfin"])
@pytest.mark.parametrize("answer", [None, []], ids=["unreachable", "no-sources"])
def test_failing_run_asks_for_media_sources_twice_as_before(monkeypatch, answer, server):
    assert _failing_run(monkeypatch, answer, server=server)[0] == CALLS_ON_FAILURE


@pytest.mark.parametrize("server, sources", [(None, [PLEX]), ("plex", [PLEX]),
                                             ("jellyfin", [JELLY])])
def test_successful_run_asks_for_media_sources_once_as_before(tunarr, server, sources):
    calls = tunarr(sources)
    channel_engine.build_library_index("http://t", server=server)
    assert calls.count("/api/media-sources") == CALLS_ON_SUCCESS


@pytest.mark.parametrize("server", [None, "plex"])
@pytest.mark.parametrize("answer, expected", [
    (None, UNREACHABLE), ([], NO_SOURCES), ([{"type": "jellyfin"}], ONLY_JELLYFIN),
], ids=["unreachable", "no-sources", "jellyfin-only"])
def test_plex_runs_keep_their_error_text(monkeypatch, answer, expected, server):
    assert _failing_run(monkeypatch, answer, server=server)[1] == expected


def test_mixed_tunarr_unscoped_reads_plex_only_as_before(tunarr):
    calls = tunarr([PLEX, JELLY])
    index = channel_engine.build_library_index("http://t")
    movie_map, show_map = index
    assert set(movie_map) == {"heat"} and set(show_map) == {"cheers"}
    assert channel_engine.library_server(index) == "plex"
    assert _libs_read(calls) == {"pm", "pt"}  # Jellyfin's libraries never fetched


def test_mixed_tunarr_scoped_to_each_server_never_borrows(tunarr):
    calls = tunarr([PLEX, JELLY])
    jf = channel_engine.build_library_index("http://t", server="jellyfin")
    assert _libs_read(calls) == {"jm", "jt"}
    assert jf[0]["heat"]["id"] == "j-heat"           # Jellyfin's own copy of Heat
    assert "cheers" not in jf[1]                      # a Plex-only show isn't borrowed
    idx = channel_engine.library_id_index(jf)
    assert all(it["ids"]["tunarr"].startswith("j-")
               for kind in ("movie", "show") for it in idx["all"][kind])

    calls.clear()
    plex = channel_engine.build_library_index("http://t", server="plex")
    assert _libs_read(calls) == {"pm", "pt"}
    assert "alien" not in plex[0] and "frasier" not in plex[1]
    assert channel_engine.library_server(plex) == "plex"


def test_scoped_run_with_no_source_for_its_server_says_to_add_it(tunarr):
    calls = tunarr([PLEX])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t", server="jellyfin")
    msg = str(e.value)
    assert "no Jellyfin media source" in msg and "Add your Jellyfin server to Tunarr" in msg
    assert not _libs_read(calls)                      # never fell back to Plex's libraries

    calls = tunarr([JELLY])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t", server="plex")
    assert str(e.value) == ONLY_JELLYFIN   # a Plex run keeps its old wording
    assert not _libs_read(calls)


def test_scoped_run_on_a_tunarr_with_no_sources_at_all(tunarr):
    tunarr([])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t", server="jellyfin")
    assert "no media sources configured" in str(e.value).lower()
    assert "Add your Jellyfin server in Tunarr" in str(e.value)


def test_unknown_server_is_refused(tunarr):
    tunarr([PLEX])
    with pytest.raises(channel_engine.ChannelEngineError):
        channel_engine.build_library_index("http://t", server="emby")


def test_unlabeled_sources_are_treated_as_before(tunarr):
    """A source with no `type` was never read by get_plex_sources (it filters on
    type == "plex"); it isn't read as Jellyfin either — the error names it."""
    calls = tunarr([_source(None, "Old", [("pm", "movies")])])
    with pytest.raises(channel_engine.ChannelEngineError) as e:
        channel_engine.build_library_index("http://t")
    assert "Found: unknown" in str(e.value)
    assert not _libs_read(calls)


# ── ids ───────────────────────────────────────────────────────────────────────────

def _jf_index(tunarr):
    tunarr([JELLY])
    return channel_engine.build_library_index_with_ids("http://t", server="jellyfin")[2]


def test_jellyfin_items_carry_tmdb_imdb_namespaced_jellyfin_and_tunarr(tunarr):
    idx = _jf_index(tunarr)
    alien = idx["by_id"]["movie"][("tmdb", "348")]
    assert alien["ids"] == {"tmdb": "348", "imdb": "tt0078748", "jellyfin": "jfsrc:bb",
                            "tunarr": "j-alien"}
    assert idx["by_id"]["movie"][("imdb", "tt0078748")] is alien
    assert idx["by_id"]["movie"][("jellyfin", "jfsrc:bb")] is alien
    frasier = idx["by_id"]["show"][("jellyfin", "jfsrc:cc")]
    assert frasier["ids"] == {"tmdb": "3452", "imdb": "tt0106004", "jellyfin": "jfsrc:cc",
                              "tunarr": "j-frasier"}


def test_plex_items_keep_exactly_their_old_ids(tunarr):
    """Tunarr sends an IMDb id for Plex items too; it must not be added to them."""
    tunarr([PLEX])
    idx = channel_engine.build_library_index_with_ids("http://t")[2]
    heat = idx["by_id"]["movie"][("tmdb", "949")]
    assert heat["ids"] == {"tmdb": "949", "plex": "plexsrc:11", "tunarr": "p-heat"}
    assert ("imdb", "tt0113277") not in idx["by_id"]["movie"]
    cheers = idx["by_id"]["show"][("tmdb", "4471")]
    assert cheers["ids"] == {"tmdb": "4471", "plex": "plexsrc:22", "tunarr": "p-cheers"}


def test_resolve_by_ids_finds_a_jellyfin_entry(tunarr):
    idx = _jf_index(tunarr)
    saved = {"tmdb": "348", "imdb": "tt0078748", "jellyfin": "jfsrc:bb", "tunarr": "j-alien"}
    item, status, _ = channel_engine.resolve_by_ids("movie", saved, "Alien", 2000, idx)
    assert status == "ok" and item["title"] == "Alien"


@pytest.mark.parametrize("still_good", ["imdb", "jellyfin", "tunarr"])
def test_jellyfin_entry_heals_through_a_spare_id(tunarr, still_good):
    idx = _jf_index(tunarr)
    saved = {"tmdb": "stale", "imdb": "stale", "jellyfin": "jfsrc:stale", "tunarr": "stale"}
    saved[still_good] = {"imdb": "tt0078748", "jellyfin": "jfsrc:bb", "tunarr": "j-alien"}[still_good]
    item, status, current = channel_engine.resolve_by_ids("movie", saved, None, None, idx)
    assert status == "healed" and current["tmdb"] == "348"


def test_library_index_keeps_its_server_through_pickle_and_copy(tunarr):
    tunarr([JELLY])
    index = channel_engine.build_library_index("http://t", server="jellyfin")
    for clone in (pickle.loads(pickle.dumps(index)), copy.copy(index), copy.deepcopy(index)):
        assert clone == index and channel_engine.library_server(clone) == "jellyfin"
    assert channel_engine.library_server(({}, {})) is None


# ── which servers are set up ─────────────────────────────────────────────────────

@pytest.mark.parametrize("cfg, expected", [
    ({}, []),
    ({"plex_url": "http://p", "plex_token": "t"}, ["plex"]),
    ({"plex_url": "http://p"}, []),
    ({"plex_servers": [{"url": "http://p", "token": "t"}]}, ["plex"]),
    ({"plex_servers": [{"url": "http://p"}]}, ["plex"]),                # LAN, no token
    ({"plex_servers": [{"url": "http://p", "token": ""}]}, ["plex"]),   # as Settings saves it
    ({"plex_servers": [{"token": "t"}, {"url": "http://p2", "token": "t2"}]}, ["plex"]),
    ({"jellyfin_url": "http://j"}, []),
    ({"jellyfin_api_key": "k"}, []),
    ({"jellyfin_url": "http://j", "jellyfin_api_key": "k"}, ["jellyfin"]),
    ({"plex_url": "http://p", "plex_token": "t",
      "jellyfin_url": "http://j", "jellyfin_api_key": "k"}, ["plex", "jellyfin"]),
])
def test_configured_servers(cfg, expected):
    assert channel_engine.configured_servers(cfg) == expected


def test_half_finished_jellyfin_setup_says_exactly_that():
    err = channel_engine.server_not_set_up_error("jellyfin", {"jellyfin_url": "http://j"})
    msg = str(err)
    assert "Tunarr has a Jellyfin source" in msg
    assert "jellyfin_url" in msg and "jellyfin_api_key" in msg
    assert "Plex" not in msg
    assert channel_engine.server_not_set_up_error(
        "jellyfin", {"jellyfin_url": "http://j", "jellyfin_api_key": "k"}) is None


def test_half_finished_plex_setup_says_exactly_that():
    msg = str(channel_engine.server_not_set_up_error("plex", {}))
    assert "Tunarr has a Plex source" in msg and "Jellyfin" not in msg
    assert channel_engine.server_not_set_up_error(
        "plex", {"plex_url": "http://p", "plex_token": "t"}) is None


# ── config: the Jellyfin API key is a secret like the others ────────────────────

SAVED = {"tunarr_url": "http://tunarr:8000",
         "plex_url": "http://plex:32400", "plex_token": "PLEX-SECRET",
         "jellyfin_url": "http://jelly:8096", "jellyfin_api_key": "JF-SECRET"}


@pytest.fixture
def cfg_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "DATA_DIR", tmp_path)
    (tmp_path / "config.json").write_text(json.dumps(SAVED))
    return tmp_path


def _saved(cfg_dir):
    return json.loads((cfg_dir / "config.json").read_text())


def _save(**body):
    cr.save_config(cr.ConfigModel(**{"tunarr_url": SAVED["tunarr_url"],
                                     "plex_url": SAVED["plex_url"], "plex_token": cr.MASK,
                                     **body}))


def test_get_config_masks_the_jellyfin_key(cfg_dir):
    out = cr.get_config()
    assert out["jellyfin_api_key"] == cr.MASK
    assert out["jellyfin_url"] == "http://jelly:8096"
    assert "JF-SECRET" not in json.dumps(out)


def test_masked_key_with_the_same_url_keeps_the_saved_key(cfg_dir):
    _save(jellyfin_url="http://jelly:8096/", jellyfin_api_key=cr.MASK)
    assert _saved(cfg_dir)["jellyfin_api_key"] == "JF-SECRET"


def test_masked_key_alone_keeps_the_saved_key(cfg_dir):
    _save(jellyfin_api_key=cr.MASK)
    assert _saved(cfg_dir)["jellyfin_api_key"] == "JF-SECRET"


def test_masked_key_with_a_new_url_is_refused(cfg_dir):
    with pytest.raises(HTTPException) as e:
        _save(jellyfin_url="http://attacker", jellyfin_api_key=cr.MASK)
    assert e.value.status_code == 400
    assert _saved(cfg_dir) == SAVED


def test_saved_jellyfin_key_only_for_its_own_url():
    assert cr.saved_jellyfin_key_for(SAVED, "http://jelly:8096/") == "JF-SECRET"
    assert cr.saved_jellyfin_key_for(SAVED, "http://attacker") == ""
    # no saved URL: a blank URL must not unlock the key
    assert cr.saved_jellyfin_key_for({"jellyfin_api_key": "K"}, "") == ""


def test_new_url_without_a_key_drops_the_saved_key(cfg_dir):
    _save(jellyfin_url="http://attacker")
    cfg = _saved(cfg_dir)
    assert cfg["jellyfin_url"] == "http://attacker"
    assert "jellyfin_api_key" not in cfg and "JF-SECRET" not in json.dumps(cfg)


def test_clearing_the_url_drops_the_key(cfg_dir):
    _save(jellyfin_url="")
    cfg = _saved(cfg_dir)
    assert "jellyfin_url" not in cfg and "jellyfin_api_key" not in cfg
    _save(jellyfin_url="http://attacker")   # setting a URL again doesn't bring it back
    assert "JF-SECRET" not in json.dumps(_saved(cfg_dir))


def test_clearing_the_url_with_a_masked_key_drops_the_key(cfg_dir):
    _save(jellyfin_url="", jellyfin_api_key=cr.MASK)
    assert "jellyfin_api_key" not in _saved(cfg_dir)


def test_same_url_without_a_key_keeps_the_saved_key(cfg_dir):
    _save(jellyfin_url="http://jelly:8096/")
    assert _saved(cfg_dir)["jellyfin_api_key"] == "JF-SECRET"


def test_settings_save_without_jellyfin_fields_keeps_them(cfg_dir):
    _save()
    cfg = _saved(cfg_dir)
    assert cfg["jellyfin_url"] == "http://jelly:8096" and cfg["jellyfin_api_key"] == "JF-SECRET"


def test_a_new_jellyfin_key_is_saved(cfg_dir):
    _save(jellyfin_url="http://new:8096", jellyfin_api_key="NEW-KEY")
    cfg = _saved(cfg_dir)
    assert cfg["jellyfin_url"] == "http://new:8096" and cfg["jellyfin_api_key"] == "NEW-KEY"
