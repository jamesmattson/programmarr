# API Reference

Exhaustive endpoint and external-API tables, relocated out of `CLAUDE.md` (which
keeps only a pointer here). The **router source** is the real source of truth — if a
table here disagrees with the code, the code wins. Keep this in sync when endpoints
change; don't restate it back into `CLAUDE.md`.

**`server` parameter (#36).** Routes marked *server* below take an optional `server`
(`"plex"` / `"jellyfin"`). Absent = the default run server (`channel_engine.run_server`:
Jellyfin when it is the only server set up, otherwise Plex), so a Plex user's requests are
unchanged. An unknown server is a **400**, and so is naming a server that isn't set up — on
the library lookup and recipe preview that check applies to `jellyfin` only (a Plex request
there behaves as before), and it always comes before any Tunarr read.

## Status / Guide API Endpoints (`backend/routers/status_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/status` | Connection status: `{tunarr:{ok,url,error?}, plex:{ok,url,error?}}` for the **saved** config. An HTTP error is `ok:false` — a 401 from an auth-protected Tunarr is a failure, not a healthy server |
| POST | `/api/test-connection` | Body `{tunarr_url, tunarr_username, tunarr_password, plex_url, plex_token}`. Tests credentials the user has typed but has **not saved** — this is what lets Onboarding refuse to green-light a typo. Only the sides supplied are tested. A secret sent as the mask falls back to the stored value. Never leaves the tested credential applied to the process. Plex results may carry `token_unverified: true` + a `note` when the server allows unauthenticated local access — the library is readable but the token itself was not proven |
| GET | `/api/guide` | Fetch and parse Tunarr's XMLTV feed. Returns `{channels:[{number,name,icon?}], programmes:[{number,start,stop,title,episode?}], error?}`. Channels sorted by number; timestamps as ISO 8601. Never throws — returns `error` field on failure. |
| GET | `/api/config/status` | `{configured, has_tmdb, has_auth, servers, run_server, kept_channel_numbers}`. `servers` = media servers set up (`["plex"]`, `["plex","jellyfin"]`…); `run_server` = the default run server; `kept_channel_numbers` = numbers of `channels.json` channels (and `channels.kept.json` parked ones) that belong to another server than `run_server` (a Nuke keeps them; an unreadable file counts as none here). The Run page uses the last three for its Nuke wording. No Tunarr call: kept channels that aren't in `channels.json` only show up in deploy-preview. |
| GET | `/api/tunarr/channels` | Live channel list from Tunarr: `[{number,name,id?}]` |
| GET | `/api/tunarr/source-types` | The type of each media source in Tunarr, e.g. `["plex","jellyfin"]`; **502** if it can't be read. For the wording of the Run page's Nuke card. |
| GET | `/api/tunarr/filler-lists` | Filler lists in Tunarr: `[{id,name,contentCount}]` — powers the Commercials picker |
| GET | `/api/update-check?current=<semver>` | Compares the newest published GitHub release against the running version (passed as `current`). Cached server-side ~6 h. Honors the `update_check_enabled` config flag — returns `{"enabled":false}` when off. Returns `{enabled, update_available, current, latest, name, url}`. |

## Channels API Endpoints (`backend/routers/channels_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/channels` | Full `channels.json`: `{channels, orphaned, suggested_channels}` |
| PUT | `/api/channels` | Overwrite entire `channels.json` |
| GET | `/api/channels/{number}` | Single channel by number; 404 if not found |
| PUT | `/api/channels/{number}` | In-place update of one channel; 404 if not found |
| DELETE | `/api/channels/{number}` | Remove one channel; 404 if not found |
| POST | `/api/channels/{number}/apply` | **Save-and-Apply**: push one channel to Tunarr **in place** (preserves Tunarr id/Plex mapping). The channel must already exist in Tunarr and in `channels.json`. Acquires `deploy_lock` to avoid racing the scheduler. Returns `{ok,number,program_count}`; 404 if not in `channels.json`, 400 if Tunarr not configured, 409 on engine error, including Tunarr refusing the programming. An entry found through a **spare id** (its first id went stale) gets the item's current ids written back into `channels.json`; an entry found only by title + year is never rewritten. Clears the library cache once Tunarr has been patched, even if a later step fails. |
| GET | `/api/channels/{number}/review` | Checks one channel against the library **now**, without deploying or writing anything: `{missing_count, missing:[{label,why}], healed_count, ambiguous_count, ambiguous:[{label,kind,current,options:[{kind,title,year,entry}]}]}` (lists capped, counts true). `ambiguous` lists plain titles that name more than one movie/show; `current` indexes the option that plays now; each option's `entry` is the pinned entry to save. `?refresh=true` rescans. 404 if not in `channels.json`, 400 if Tunarr not configured, 502 if Tunarr can't be read. |
| POST | `/api/channels/{number}/icon` | Set/pin the channel's Tunarr icon. Body `{"mode": "badge"\|"tmdb"\|"custom"\|"clear", "url"?}`. badge/tmdb/custom pin the choice in channels.json (skipped by automatic art passes); clear resets to the Tunarr default and unpins. 409 if the channel isn't deployed or no verified TMDB logo exists. |
| GET | `/api/library/titles` | Titles from `plex_library.csv` (for autocomplete) |
| GET | `/api/library/lookup` | `?title=…[&kind=movie\|show][&refresh=true]` — every movie/show in the Tunarr library with exactly that title (case-insensitive; two library copies of one item count once), oldest first: `{matches:[{kind,title,year,entry}]}`, where `entry` is the ready-to-save pinned entry (`{"movie": "Aladdin", "year": 2019, "ids": {...}}`). Used by the editor's Add box. Served from the library cache. *server* (`&server=jellyfin` searches the Jellyfin index; the editor passes the open channel's server). 400 for a bad `kind` or Tunarr not configured; 502 if Tunarr can't be read. |

## Pipeline API Endpoints (`backend/routers/pipeline_router.py`)

| Method | Path | Description |
|--------|------|-------------|
| GET | `/api/pipeline/libraries` | List Plex library sections filtered to `movie` and `show` types (`{key, title, type}`), plus Tunarr's other sources. *server*: a Plex run never lists Tunarr's Jellyfin sources; a Jellyfin run lists **only** Tunarr's Jellyfin libraries, as `tunarr:<library id>` keys (`{key, title, type, server}`). |
| POST | `/api/pipeline/export` | SSE-stream `export.py`; JSON body `{"no_crossref": bool, "movie_sections": ["1","2"], "tv_sections": ["3"]}` — sections are Plex section keys; `null` = auto-detect, `[]` = skip that type. *server* (body field): a Jellyfin export builds `plex_library.csv` from Tunarr's Jellyfin libraries and records `"server": "jellyfin"` in `export_summary.json`. |
| GET | `/api/pipeline/csv` | Download `plex_library.csv` |
| GET | `/api/pipeline/csv/info` | Stats: rows, movies, tv_shows, skipped counts, preview lines |
| GET | `/api/pipeline/facets` | **Facets v2** — one CSV pass returning everything the Planner candidate list needs: `genres:{canonical,more}` (canonical always present; `more` ≥ `min_items`), `decades`, `genre_decade` matrix (≥6), `blends` genre-pairs (≥6), entity lists `studios`(≥4)/`directors`(≥3)/`actors`(≥4, capped 60), `tv_genres`(≥3), `marathons` (every show with ≥2 episodes, `{title,episodes,seasons}` sorted desc — drives the per-show marathon candidates), `networks` (TV Studio values ≥ `NETWORK_MIN=3`, same `{value,count}` shape as studios), `tv_movie_genres`, plus `movies`/`tv_shows`/`marathon_count`. Thresholds are module constants in `pipeline_router.py`. |
| GET | `/api/pipeline/programming-blocks` | **Classic TV Blocks catalog.** Reads `programming_blocks.json` (repo root / `/app` in Docker), intersects each block's `shows` against the library TV titles (case-insensitive), returns blocks with `present_count ≥ BLOCK_MIN=3`. Shape: `[{name, era, network, shows, present_shows, present_count}]`. |
| GET | `/api/pipeline/franchises` | **Franchise candidates** — on-demand, cached. Returns `[{name, source, members:[{title,year,type}]}]` where members are filtered to titles present in `plex_library.csv`. Source 1 (`source="plex"`): fetches all Plex collection children via `/library/metadata/{ratingKey}/children`. Source 2 (`source="tmdb"`, only if `tmdb_api_key` configured): looks up `belongs_to_collection` per movie, groups by collection, keeps collections with ≥ `FRANCHISE_MIN=2` library members not already covered by a Plex collection. Results cached to `data/franchise_cache.json` keyed by CSV mtime+size. Pass `?refresh=1` to force re-scan. Network/TMDB failures return Plex-only results — never 500s. |
| POST | `/api/pipeline/compose` | **Planner v2 deterministic resolver.** Body `ComposeRequest{specs:[CandidateSpec], start}`. Each `CandidateSpec{kind, …}` (`kind` ∈ genre / genre_decade / blend / studio / director / actor / tv_genre / marathon / tv_movie_mix / **network** / **programming_block** / **franchise**) is resolved against `plex_library.csv` into a title list; empties skipped + reported. `network` matches TV show `Studio` values; `programming_block` intersects spec's `titles` field with library TV show titles; `franchise` intersects spec's `titles` against both movies + TV, sorted by year ascending. Writes **`channels.draft.json`** with sequential tight-packed numbering, stepping over the numbers of `channels.json` channels that belong to another server, and of unrecorded Tunarr channels a Nuke would keep (see deploy-selective; skipped if Tunarr can't be read). *server* (body field; default = the last export's server — a request that contradicts the export is a 400). A Jellyfin draft carries a top-level `"server": "jellyfin"` and every channel is tagged. Returns `{count, channels:[{number,name,items}], skipped}`. |
| GET | `/api/pipeline/prompt` | **Legacy** — fetch full `PROMPT.md` (meta header included) with `{TARGET}`, preferences, and `start` (block offset) injected; query params: `target`, `preferences`, `start`. |
| POST | `/api/pipeline/prompt` | Body `PromptOptions{target, preferences, start, include_genres, exclude_genres, include_decades, exclude_decades, include_types, exclude_types}`. Strips the meta header above the first `---` and injects a `## What To Build` section. |
| POST | `/api/pipeline/validate` | Parse/validate LLM output (file upload or raw text), write **`channels.draft.json`**. With form field `append=true`, **merges** on top of the existing draft — colliding numbers bumped to next free slot, name dupes skipped (and never onto a number compose would step over); returns `added` + `skipped_dupes`. *server* (form field): appended channels follow the draft's server; asking for the other one is a 400. |
| POST | `/api/pipeline/discover-prompt` | Build the AI-extras prompt, seeded with **`channels.draft.json`** lineup and numbering from `max+1`. Body `DiscoverOptions{discover, curate_pools}`. Returns `{content, start, existing_count}`. |
| POST | `/api/pipeline/no-ai` | SSE-stream `generate_no_ai.py`; query params `start`, `genres`, `decades`, `types`, `min_items` passed through as the matching `--` flags. *server* → `--server`. |
| GET | `/api/pipeline/collections` | Fetch all Plex collections (id, name, count, section, summary, has_poster) |
| GET | `/api/pipeline/collections/{id}/poster` | Proxy Plex collection poster image |
| POST | `/api/pipeline/collections/apply` | Append selected collections into **`channels.draft.json`**. *server* (query): **400** unless `plex`, and a leftover draft for another server is replaced instead of added to (the reply's `replaced` names that server). |
| POST | `/api/pipeline/probe` | SSE-stream `create.py --probe` on the draft; protects (like the deploy) the other server's channels, recorded or not. **502** if Tunarr can't be read to find the unrecorded ones. **409** if `channels.json` (or the CLI's kept-channels sidecar `channels.kept.json`) exists but can't be read; **400** for a mixed draft (see deploy-selective). *server* (query): see below. |
| POST | `/api/pipeline/deploy` | SSE-stream `create.py` on `channels.json`; query params: `from_channel` (deploy only this number and up), `protected` (comma-separated channel numbers to preserve), `no_delete` (bool). Doesn't write `channels.json`. Legacy: like `create.py` run by hand — **without** the other-server protection the Planner deploys add (another server's channels aren't added to `--protect`). |
| POST | `/api/pipeline/deploy-selective` | **Nuke.** JSON body `DeployRequest{selections, protected_numbers, no_delete, server}` (`server`: see below); reads **`channels.draft.json`**, filters to selected entries, writes `deploy_temp.json`, SSE-streams `create.py --result`. On `returncode=0`, `_reconcile_channels_json` writes `channels.json` from the deployed set and removes the draft. If some channels failed or `create.py` died after it began changing Tunarr, only what was done is recorded and the draft is kept; if Tunarr was never touched, nothing is written. 404 without a draft. The deploy is for the **draft's server**: the other server's `channels.json` channels are always added to `--protect` (from their tags, even if that server is no longer set up) and kept in `channels.json`, also when only part of the deploy worked; `managed_names` goes to that server's planner-state file; the draft's top-level `server` key is never written to `channels.json`. A Tunarr channel in neither `channels.json` nor the sidecar (by number and name) is protected too, and named in the stream, if it plays anything from a server of another type, or programs Tunarr counts but can't place (a deleted source's programs become blank time, so that channel counts as empty and is wiped); a channel with an entry for the draft's server is kept only if it plays nothing from that server but does from others. It isn't added to `channels.json`. Refused before anything runs: **409** if `channels.json` exists but can't be read (likewise `channels.kept.json`, the channels a CLI AI import parked — those count as kept and protected, and go back into `channels.json` when the deploy is recorded); **400** if the draft holds channels of another server than its own (a mixed draft — the channels are named). Checked once earlier deploys are done, and refused in the stream (a line saying why, then `done` with `returncode=1`; the draft is kept): a selected number belongs to another server's channel, Tunarr's media sources, channel list or an unrecorded channel's programming can't be read, the draft was deployed or replaced meanwhile, or an Add/Edit for the other server was cut off and Tunarr can't be read to record what it made. |
| POST | `/api/pipeline/deploy-preview` | Body `{mode: "edit"\|"nuke", server}` (`server`: see below); the create/update/delete/unchanged/foreign buckets the next deploy would produce, no Tunarr writes. The other server's channels are listed under `foreign`, for `nuke` with the unrecorded ones a Nuke keeps (**502** if Tunarr can't be read). Same 409 / mixed-draft 400 as deploy-selective. |
| POST | `/api/pipeline/surgical-deploy` | **Add/Edit.** No body; *server* (query): see below. SSE-streams the smallest set of changes that turns `channels.json` into **`channels.draft.json`**: update in place, delete, create (through `create.py --no-delete`). A failed create is left out of `channels.json`, a failed update keeps its old entry, a failed delete keeps its entry. If anything failed, `returncode=1` and the draft is kept, so running it again does the rest. A deploy cut off by the app being killed is picked up on the next run of the same draft. Compares only the draft's server's channels and `managed_names`; the other server's are written back untouched (a same-named channel of the other server is a separate channel), and what a cut-off deploy for the other server made is recorded for that server first. 404 without a draft; same 409 / mixed-draft 400 as deploy-selective; **400** if a new channel would take another server's channel number; 400 if Tunarr not configured. |
| GET / PUT / DELETE | `/api/pipeline/planner-state` | The Planner memory: `planner_state.json` for Plex, `planner_state.jellyfin.json` for Jellyfin. *server* (query). |
| POST | `/api/pipeline/images` | SSE-stream `fetch_images.py --apply`. Skips a number whose Tunarr channel has a different name. |
| POST | `/api/pipeline/sync` | SSE-stream `sync_plex.py` |

**`server` on the deploy steps.** Optional on probe, deploy-preview, deploy-selective and
surgical-deploy: the server the user was shown. **400**, with nothing changed, if the draft is for
another one; the two deploys check again once earlier deploys are done. Not sent = the draft's
server, unchecked.

**Deploy streams.** `deploy`, `deploy-selective` and `surgical-deploy` run to the end even if the
client disconnects, and hold `deploy_lock` until then. Each ends in one `done` event; its
`returncode` is non-zero if any channel failed or couldn't be deleted. A channel with none of its
titles in the library is skipped, not failed. If `deploy-selective` or
`surgical-deploy` failed for some channels but ran to its end, saved `channels.json`, and created
(or updated) at least one, `done` also has `partial: true` and `failed: [{number, name}]`, the
channels that couldn't be created, updated or deleted. The web app runs `images` and `sync` only
after a deploy that returned 0 or was partial. (`create.py` itself, and so `deploy`, returns 3 for
partial.)

## Recipe API Endpoints (`backend/routers/recipes_router.py`)

Live-channel endpoints. Unlike the pipeline router (which spawns scripts as subprocesses), this
router imports `channel_engine` **in-process** — it adds `PROGRAMMARR_SCRIPTS` to `sys.path` so the
engine module (which lives at `/app`, not `/app/backend`) is importable. This is the same wiring the
scheduler reuses.

| Method | Path | Description |
|--------|------|-------------|
| POST | `/api/recipes/preview` | JSON body `{value, exclude?, order?, match?, server?}` (*server*: resolves against that server's index); previews the resolved titles for a live ref before saving. `match` is `"title_contains"` (default, word-boundary name match via `match_titles`) or `"franchise"` (cached-membership identity resolution via `match_franchise`, backed by the same TMDB/Wikidata data the Planner uses — `value` is the collection/franchise name). Returns `{value, match, order, count, matches:[{title, year}]}` |
| GET | `/api/recipes/status` | Scheduler state: `{enabled, paused, running, interval_hours, next_run_seconds, live_count, last_cycle, channels}`. `next_run_seconds` = seconds to next auto cycle (null if disabled/paused); `channels` = per-channel sync metadata from `recipe_state.json` |
| POST | `/api/recipes/run` | Run one cycle on demand. `apply=true` (default) patches; `apply=false` is a dry run (detect + log, no Tunarr writes). `only=<number>` scopes the cycle to one live channel. Same code path the background loop uses |
| POST | `/api/recipes/pause` | `paused=true\|false` — runtime kill switch; halts/resumes the loop without a restart |
| POST | `/api/recipes/config` | JSON body `{enabled, interval_hours}`; **merge-writes** config.json (`recipes_enabled`, `recipe_interval_hours`) so it never clobbers connection/auth keys. Returns the new status |

## Tunarr API Endpoints Used

- `GET /api/media-sources` — discover Plex source and library IDs
- `GET /api/media-libraries/{id}/programs` — all episodes/movies in a library (paged since Tunarr 2026.11; read via `channel_engine.get_library_programs`)
- `GET /api/transcode_configs` — fetch transcode config ID at runtime
- `GET /api/channels` — list existing channels
- `POST /api/channels` — create channel
- `DELETE /api/channels/{id}` — delete channel
- `POST /api/channels/{id}/programming` — set rolling schedule (body: `{"type":"random","programs":[...],"schedule":{...}}`; schedule requires `padStyle` and `randomDistribution` as of current Tunarr version)
- `PUT /api/channels/{id}` — update channel settings (used by `fetch_images.py` to set `icon.path`)

## TMDB API Endpoints Used

- `GET /3/search/tv?query=...` — search for TV show by title
- `GET /3/search/movie?query=...` — search for movie by title
- `GET /3/tv/{id}/images?include_image_language=en,null` — fetch logo images for a TV show
- `GET /3/movie/{id}/images?include_image_language=en,null` — fetch logo images for a movie
- Images served from `https://image.tmdb.org/t/p/original/{file_path}`

## Plex API Endpoints Used

- `GET /library/sections` — discover library section keys
- `GET /library/sections/{key}/all?type=1` — all movies with full metadata
- `GET /library/sections/{key}/all?type=2` — all TV shows with full metadata

No dependencies beyond the Python standard library.
