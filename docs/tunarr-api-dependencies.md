# Tunarr API surface Programmarr depends on

Every Tunarr endpoint Programmarr calls, what it uses each one for, and the specific
response fields it reads. Written for two audiences:

- **Tunarr maintainers**, as a concrete answer to "what would a breaking change break?"
  Anything on this list is load-bearing for at least one downstream tool.
- **Programmarr contributors**, as the list of places an upstream change can bite us.

Verified against **Tunarr 1.3.13**; the custom-show parts against the source of 1.3.2 and
2026.9.3 to 2026.12.1. Programmarr does not gate on a version number — it
probes for the endpoints it needs and reports what's missing, because a missing endpoint
is directly observable and a minimum-version guess isn't.

## Endpoints

| Method | Endpoint | Used for | Response fields read |
|---|---|---|---|
| GET | `/api/version` | Diagnostics; shown in the UI and asked for in bug reports | `tunarr` |
| GET | `/api/media-sources` | Find Plex sources and their libraries | `type`, `name`, `uri`, `libraries[].id`, `libraries[].name`, `libraries[].mediaType`, `libraries[].enabled` |
| GET | `/api/media-libraries/{id}/programs` | Index the whole library — the core read. Paged (`{total, result}`, max 1000/page) since Tunarr #2423 (2026.11); `channel_engine.get_library_programs` reads every page and still accepts the old bare list | `id`, `program.title`, `program.show.uuid`, `program.show.title`, `program.showId`, `program.state`, `program.releaseDate` |
| GET | `/api/transcode_configs` | Pick a transcode config when creating channels | `id`, `name` |
| GET | `/api/channels` | List channels; look up by number | `id`, `number`, `name` |
| GET | `/api/channels/{id}` | Read a full channel to edit its icon | whole object (round-tripped) |
| POST | `/api/channels` | Create a channel | `id` |
| PUT | `/api/channels/{id}` | Set/clear a channel icon | whole object (round-tripped) |
| DELETE | `/api/channels/{id}` | Remove channels on a wipe-and-rebuild deploy | — |
| GET | `/api/channels/{id}/programming` | Read the current lineup — drives change detection and pre-delete backups | `programs` (dict keyed by program id), `lineup[].type`, `lineup[].id`, `schedule.slots[].type`, `schedule.slots[].customShowId` |
| POST | `/api/channels/{id}/programming` | Write a channel's schedule | — |
| GET | `/api/custom-shows` | Find the custom shows Programmarr made, by name | `id`, `name` |
| POST | `/api/custom-shows` | Make the custom show a channel's movies play from | `id` |
| DELETE | `/api/custom-shows/{id}` | Remove one that was replaced, or whose channel is gone | — |
| GET | `/api/custom-shows/{id}/programs` | Read all of a live channel's movies for change detection | `[].id` |
| POST | `/api/upload/image` | Upload generated channel badge art | `fileUrl` |
| GET | `/api/filler-lists` | Populate the commercials picker | `id`, `name`, `contentCount` |
| GET | `/api/xmltv.xml` | Plex DVR sync and the guide grid | channel ids of the form `C{number}.{...}.tunarr.com` |

## Request payload shapes we depend on

Three request bodies are effectively a contract. If one changes shape, Programmarr
writes a channel that looks fine and plays nothing.

**`POST /api/channels/{id}/programming`** — the schedule payload
(`channel_engine.build_schedule`):

```json
{
  "type": "random",
  "programs": ["<program id>", "..."],
  "schedule": {
    "type": "random",
    "flexPreference": "end",
    "maxDays": 30,
    "padMs": 0,
    "padStyle": "episode",
    "randomDistribution": "uniform",
    "slots": [
      { "type": "show", "id": "<uuid>", "showId": "<show id>",
        "order": "next|shuffle", "weight": 1, "cooldownMs": 0 },
      { "type": "custom-show", "id": "<uuid>", "customShowId": "<custom show id>",
        "order": "next|shuffle", "weight": 1, "cooldownMs": 0 }
    ]
  }
}
```

A channel has at most one `custom-show` slot, holding all its movies. Channels set to strict
release order post `{"type": "manual", "lineup": [...], "append": false}` instead and use no
custom show.

`padMs` opens the gaps that `fillerCollections` fills at playback — that's how
Programmarr does commercials between shows.

**`POST /api/custom-shows`** — a channel's movies, oldest first
(`channel_engine._create_custom_show`):

```json
{
  "name": "Action Movies [Programmarr 0123456789ab]",
  "programs": [{ "type": "content", "id": "<program id>", "duration": 7200000 }],
  "syncMediaSourceId": null,
  "syncMediaSourceType": null,
  "syncExternalPlaylistId": null
}
```

The 12 characters are a hash of the channel's id. The name is the only mark of ownership:
Programmarr never deletes a custom show whose name isn't in this form.

**Older Tunarr.** Tunarr 2026.10.4 removed the `movie` slot from random schedules. If
`POST /api/custom-shows` fails, as it does on 1.3.2, which wants fuller program objects,
Programmarr posts `{"type": "movie", "order": "chronological|shuffle", ...}` instead. It
tries the custom show first every time and doesn't check the version.

**`POST /api/channels`** — the create body (`create.py:create_channel`) sets
`transcodeConfigId`, `streamMode`, `groupTitle`, `guideMinimumDuration`,
`fillerRepeatCooldown`, `fillerCollections`, `disableFillerOverlay`, `stealth`,
`subtitlesEnabled`, `icon`, `offline`, `watermark`, `onDemand`.

## Behaviours we rely on, beyond the shapes

These aren't endpoints, but a change to any of them would be just as breaking:

- **`program.state == "missing"` marks unplayable content** rather than removing it.
  Programmarr counts non-missing programs to pick between duplicate copies of a show
  across libraries, so a dead duplicate can't shadow the real one.
- **A channel's Tunarr `id` is stable across programming updates.** Auto-updating
  channels patch programming in place specifically so the id survives — recreating a
  channel breaks the Plex DVR mapping that points at it.
- **`programs` in the programming response is keyed by program id**, and those ids match
  the ones from `/api/media-libraries/{id}/programs`. That shared id-space is what makes
  change detection possible without a state file.
- **A `custom-show` slot with `order: "next"` plays the show in its stored order.** That is
  how movies stay in release order.
- **`programs` in the programming response covers only what airs in the lineup**, about 30
  days. A channel can have more movies than that, so change detection adds the ids from
  `/api/custom-shows/{id}/programs`, which are in the same id-space.
- **The contents of a deleted custom show read as an empty list** (`200 []`). Programmarr takes
  that, or a 404, to mean the channel needs rebuilding. Any other failure skips the channel.
- **Deleting a channel leaves its custom show**, so Programmarr deletes it itself.
- **A 4xx other than 408 means nothing was changed.** After a 5xx or no answer, Programmarr
  keeps the new custom show, since the schedule may have been saved.
- **XMLTV channel ids encode the channel number** as the first dotted segment
  (`C10.97.tunarr.com` → channel 10). Plex DVR sync parses this.

## What would help most

Ranked by how much breakage it would prevent, not by effort:

1. **A stable id-space between `/programs` and `/channels/{id}/programming`.** More load-bearing than any single endpoint — it's what lets a tool diff desired against actual without keeping its own state.
2. **Advance notice on the programming payload shape.** A silent change here fails quietly: the channel is created, the write is accepted, nothing plays.
3. **`/api/media-sources` and `/api/media-libraries/{id}/programs` staying stable**, or changing behind a version. Everything else is recoverable; without these there's no library to read.
4. **Anything version-ish on responses** — a header, a field, `/api/version` semantics that are safe to compare — so downstream tools can adapt instead of guessing.

Not asking for a frozen API. Knowing which parts are intentionally stable versus
in-flux is worth more than stability itself.
