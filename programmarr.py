#!/usr/bin/env python3
"""programmarr.py - Interactive CLI for the Programmarr pipeline."""

import argparse
import json
import os
import subprocess
import sys
import urllib.request

import channel_engine
from create import EXIT_PARTIAL

RESET  = "\033[0m"
BOLD   = "\033[1m"
DIM    = "\033[2m"
GREEN  = "\033[32m"
YELLOW = "\033[33m"
CYAN   = "\033[36m"
RED    = "\033[31m"

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))


def data_dir():
    """Where config.json, channels.json and every other data file live: the folder
    PROGRAMMARR_DATA names (the web app's setting, so both share one record), else the
    folder this script is in."""
    folder = os.environ.get("PROGRAMMARR_DATA")
    return os.path.abspath(folder) if folder else SCRIPT_DIR


# The media server this session's runs are for (--server); None = each script's default
# (export: Jellyfin when it's the only server set up, else Plex; later steps: whatever
# the export read).
SERVER = None


def server_args():
    return ["--server", SERVER] if SERVER else []


def session_server():
    """The server this run is for: --server, else the server the export read
    (export_summary.json), else Plex."""
    return SERVER or channel_engine.export_server(data_dir()) or "plex"


def tag_for_run(channels):
    """Tag channels the LLM wrote for the server this run is for (session_server).
    Jellyfin channels get "server": "jellyfin"; Plex channels carry no tag. True if
    anything changed."""
    return channel_engine.tag_channels(channels, session_server())


def run(cmd):
    return subprocess.run([sys.executable, os.path.join(SCRIPT_DIR, cmd[0]), *cmd[1:]],
                          cwd=data_dir())


LOGO = BOLD + CYAN + r"""
______
| ___ \
| |_/ / __ ___   __ _ _ __ __ _ _ __ ___  _ __ ___   __ _ _ __ _ __
|  __/ '__/ _ \ / _` | '__/ _` | '_ ` _ \| '_ ` _ \ / _` | '__| '__|
| |  | | | (_) | (_| | | | (_| | | | | | | | | | | | (_| | |  | |
\_|  |_|  \___/ \__, |_|  \__,_|_| |_| |_|_| |_| |_|\__,_|_|  |_|
                 __/ |
                |___/
""" + RESET


def header(title):
    print(LOGO)
    bar = "-" * 52
    print(f"{BOLD}{CYAN}{bar}{RESET}")
    print(f"{BOLD}{CYAN}  {title}{RESET}")
    print(f"{BOLD}{CYAN}{bar}{RESET}\n")


def step(msg):
    print(f"\n{BOLD}>> {msg}{RESET}")


def success(msg):
    print(f"{GREEN}[ok] {msg}{RESET}")


def warn(msg):
    print(f"{YELLOW}[!] {msg}{RESET}")


def error(msg):
    print(f"{RED}[x] {msg}{RESET}")


def ask(prompt, default=None):
    suffix = f" [{default}]" if default is not None else ""
    val = input(f"{prompt}{suffix}: ").strip()
    return val if val else (default or "")


def ask_yn(prompt, default="n"):
    suffix = "[y/N]" if default.lower() == "n" else "[Y/n]"
    val = input(f"{prompt} {suffix}: ").strip().lower()
    if not val:
        return default.lower() == "y"
    return val in ("y", "yes")


# ── Config setup ──────────────────────────────────────────────────────────────

def setup_config():
    header("First-time setup")
    print("No config.json found. Let's set one up.\n")

    tunarr_url = ask("Tunarr URL", "http://192.168.1.10:8000")
    plex_url   = ask("Plex URL",   "http://192.168.1.10:32400")
    plex_token = ask("Plex token")
    tmdb_key   = ask("TMDB API key (optional - for channel logos, press Enter to skip)", "")

    config = {
        "tunarr_url": tunarr_url,
        "plex_url":   plex_url,
        "plex_token": plex_token,
    }
    if tmdb_key:
        config["tmdb_api_key"] = tmdb_key

    config_path = os.path.join(data_dir(), "config.json")
    with open(config_path, "w", encoding="utf-8") as f:
        json.dump(config, f, indent=4)

    print()
    success("Config saved to config.json.")


# ── Shared steps ──────────────────────────────────────────────────────────────

def load_config():
    path = os.path.join(data_dir(), "config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def fetch_tunarr_channels():
    """Return the list of channels currently in Tunarr, or None on failure."""
    config = load_config()
    url = config.get("tunarr_url", "").rstrip("/") + "/api/channels"
    try:
        with urllib.request.urlopen(url, timeout=5) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def load_channels_json():
    path = os.path.join(data_dir(), "channels.json")
    if not os.path.exists(path):
        return None
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


# ── The other server's channels ───────────────────────────────────────────────
# A run is for one server. Every channel of another server in channels.json is kept:
# it stays in the file with its number, and create.py protects it in Tunarr. With a
# Plex-only channels.json there is nothing to keep and every step is unchanged.

# Temp file of this run's channels for create.py; removed after the deploy. Its name
# matches .gitignore's channels*.json, so a leftover copy is never committed.
CLI_DEPLOY_FILE = "channels.cli_deploy.json"


def _record_path():
    return os.path.join(data_dir(), "channels.json")


def read_saved_channels():
    """channels.json's channels ([] if there is none), or None after printing why when
    it (or the kept-channels sidecar) can't be read — the run stops before anything
    changes."""
    try:
        saved = channel_engine.read_channel_record(_record_path())
        channel_engine.read_kept_sidecar(_record_path())
        return saved
    except channel_engine.ChannelEngineError as e:
        error(str(e))
        return None


def kept_for(server, quiet=False):
    """The channels a run for `server` keeps: channels.json's other-server channels plus
    any parked in the kept-channels sidecar (channel_engine.kept_with_sidecar). None
    (after printing why, unless `quiet`) when either file can't be read."""
    try:
        return channel_engine.kept_with_sidecar(
            channel_engine.read_channel_record(_record_path()),
            channel_engine.read_kept_sidecar(_record_path()), server)
    except channel_engine.ChannelEngineError as e:
        if not quiet:
            error(str(e))
        return None


def server_label(channels):
    return " / ".join(channel_engine.SERVER_NAMES.get(s, s)
                      for s in channel_engine.servers_of(channels))


def _without_tag(ch):
    return {k: v for k, v in ch.items() if k != "server"}


def restore_kept_channels(kept):
    """Put the other server's channels back into channels.json after the LLM output was
    saved over it: LLM channels on a kept number move to the next free number. A kept
    channel that is still in the file (it wasn't fully replaced) is not doubled."""
    path = os.path.join(data_dir(), "channels.json")
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    kept_bodies = [_without_tag(ch) for ch in kept]
    own = [ch for ch in data["channels"] if _without_tag(ch) not in kept_bodies]
    moved = channel_engine.renumber_clear_of(own, channel_engine.numbers_in_use(kept))
    data["channels"] = sorted(own + kept, key=lambda c: c.get("number") or 0)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    # channels.json holds them again: the sidecar parked for this import goes.
    try:
        channel_engine.settle_kept_sidecar(path, data["channels"], session_server())
    except (OSError, channel_engine.ChannelEngineError) as e:
        warn(f"Couldn't tidy {channel_engine.KEPT_SIDECAR} ({e}); channels.json is saved.")
    success(f"Kept {len(kept)} {server_label(kept)} channel(s) in channels.json.")
    for old, new in moved:
        warn(f"Channel #{old} moved to #{new} (#{old} belongs to a kept channel).")


def find_unrecorded(server, recorded, from_ch=None, protected=()):
    """channel_engine.unrecorded_to_keep for this run, or None after printing why when
    Tunarr can't be read."""
    cfg = load_config()
    channel_engine.set_tunarr_auth_from_config(cfg)
    try:
        return channel_engine.unrecorded_to_keep(
            (cfg.get("tunarr_url") or "").rstrip("/"), server, recorded, from_ch, protected)
    except channel_engine.ChannelEngineError as e:
        error(f"{e}. Nothing was changed in Tunarr. Try again once it answers.")
        return None


def number_around_unrecorded(server, recorded, kept):
    """Move this run's channels in channels.json off the numbers of channels only Tunarr
    knows of that the deploy will keep. `recorded` is the record from before the LLM output
    replaced it. False (after printing why) when Tunarr can't be read."""
    unrecorded = find_unrecorded(server, recorded, protected=channel_engine.numbers_in_use(kept))
    if unrecorded is None:
        return False
    if not unrecorded:
        return True
    with open(_record_path(), encoding="utf-8") as f:
        data = json.load(f)
    own = [ch for ch in data["channels"] if channel_engine.channel_server(ch) == server]
    moved = channel_engine.renumber_clear_of(own, channel_engine.numbers_in_use(kept + unrecorded))
    if moved:
        data["channels"].sort(key=lambda c: c.get("number") or 0)
        with open(_record_path(), "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
    for old, new in moved:
        warn(f"Channel #{old} moved to #{new} (#{old} belongs to a kept channel).")
    return True


def keep_args_for(server, from_ch=None, recorded=None, again=False):
    """Extra create.py args so a deploy for `server` (from channel `from_ch` up) keeps every
    other server's channel, in channels.json or not (channel_engine.unrecorded_to_keep):
    deploy only this server's channels (from a temp file) and --protect the others'
    numbers. [] when there is nothing to keep; None (after printing why) when
    channels.json, the sidecar or Tunarr can't be read, or one of this run's channels sits
    on a number a kept channel holds (create.py would then put two channels there).
    `recorded` is what channels.json held before this run rewrote it (default: what it holds
    now). Its channels may be wiped even if they play from other servers too; one that only
    the new lineup names may not. `again`: don't repeat what is kept."""
    kept = kept_for(server)
    if kept is None:
        return None
    saved = channel_engine.read_channel_record(_record_path())
    held = channel_engine.numbers_in_use(kept)
    recorded = saved if recorded is None else recorded
    unrecorded = find_unrecorded(
        server, recorded + channel_engine.read_kept_sidecar(_record_path()), from_ch, held)
    if unrecorded is None:
        return None
    if unrecorded and not again:
        print(f"\n{channel_engine.unrecorded_note(unrecorded)}")
    held |= channel_engine.numbers_in_use(unrecorded)
    if not held:
        return []
    own = [ch for ch in saved if channel_engine.channel_server(ch) == server]
    clash = [ch for ch in own if ch.get("number") in held]
    if clash:
        listed = ", ".join(f"#{ch.get('number')} {ch.get('name', '')}".strip() for ch in clash)
        whose = f"your {server_label(kept)}" if kept else "another media server's"
        error(f"These channels are on numbers {whose} channels keep: "
              f"{listed}. Give them other numbers in channels.json, then deploy again.")
        return None
    with open(_record_path(), encoding="utf-8") as f:
        form, data, _bad = channel_engine.parse_channel_text(f.read())
    out = ({**data, "channels": own} if form == "json" and isinstance(data, dict)
           else {"channels": own, "orphaned": [], "suggested_channels": []})
    with open(os.path.join(data_dir(), CLI_DEPLOY_FILE), "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2, ensure_ascii=False)
    nums = ",".join(str(n) for n in sorted(held))
    return ["--json", CLI_DEPLOY_FILE, "--protect", nums]


def validate_and_fix_channels_json(path):
    """Ensure channels.json is usable. Handles JSON dict, bare array, and JSONL."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = f.read()
    except OSError as e:
        error(f"Could not read channels.json: {e}")
        return False

    # Standard JSON first (dict or bare array), else JSONL — channel_engine.parse_channel_text
    form, parsed, bad_lines = channel_engine.parse_channel_text(raw)
    if form == "json":
        data = parsed
        if isinstance(data, dict) and "channels" in data:
            if isinstance(data["channels"], list) and tag_for_run(data["channels"]):
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                success(f"channels.json ready: {len(data['channels'])} channels.")
            return True
        if isinstance(data, list):
            warn("channels.json is a bare JSON array — wrapping automatically.")
            tag_for_run(data)
            data = {"channels": data, "orphaned": [], "suggested_channels": []}
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2)
            success(f"channels.json ready: {len(data['channels'])} channels.")
            return True
        error('channels.json must have a "channels" key. Fix it and try again.')
        return False

    # JSONL — one channel object per line
    channels = parsed

    if bad_lines:
        warn(f"Skipped {len(bad_lines)} malformed line(s): {bad_lines}")

    if not channels:
        error("channels.json contains no valid channel objects. Fix it and try again.")
        return False

    warn(f"Detected JSONL format — converting ({len(channels)} channels).")
    tag_for_run(channels)
    data = {"channels": channels, "orphaned": [], "suggested_channels": []}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    success(f"channels.json ready: {len(channels)} channels.")
    return True


def confirm_deploy_scope(server=None):
    """Check Tunarr for existing channels and let the user choose deploy scope.
    Returns extra_args to pass to probe_and_deploy ([] for full wipe, ['--from', N] for partial).
    With `server`, says which other server's channels either choice keeps (if any)."""
    existing = fetch_tunarr_channels()

    if not existing:
        return []

    kept = []
    if server is not None:
        kept = kept_for(server, quiet=True) or []   # unreadable: probe_and_deploy says why

    nums = sorted(ch.get("number", 0) for ch in existing)
    count = len(nums)
    print(f"\n{YELLOW}[!] Tunarr currently has {count} channel(s) (#{nums[0]}–#{nums[-1]}).{RESET}")
    print(f"\n  1) Wipe all and deploy fresh  {DIM}(full rebuild — recommended when channels.json changed significantly){RESET}")
    print(f"  2) Preserve channels below a number  {DIM}(keep lower channels and their custom images){RESET}")
    if kept:
        print(f"  {DIM}Either way, your {len(kept)} {server_label(kept)} channel(s) are kept "
              f"— this run only wipes {channel_engine.SERVER_NAMES.get(server, server)} channels.{RESET}")

    choice = input("\nChoice [1]: ").strip() or "1"

    if choice == "2":
        from_num = ask("Preserve channels below number", str(nums[-1] + 1))
        return ["--from", from_num]

    return []


def _from_number(args):
    try:
        return int(args[args.index("--from") + 1])
    except (ValueError, IndexError):
        return None


def probe_and_deploy(extra_args=None, server=None, recorded=None):
    """Run probe, print output, ask confirmation, deploy if yes.
    Returns True if it finished and there are new channels, even if others failed.
    With `server`, the other server's channels are kept (keep_args_for). That is looked up
    again once the user says yes: a web deploy may have run while the question waited. If
    the answer or channels.json is different by then, nothing is deployed."""
    extra = list(extra_args or [])
    recheck = None
    if server is not None:
        def plan(again=False):
            keep = keep_args_for(server, _from_number(extra_args or []), recorded, again)
            if not os.path.exists(_record_path()):
                return keep, None
            with open(_record_path(), "rb") as f:
                return keep, f.read()

        shown = plan()
        if shown[0] is None:
            return False
        extra += shown[0]

        def recheck():
            now = plan(again=True)
            if now[0] is not None and now != shown:
                error("The channels in Tunarr or channels.json changed since the dry run "
                      "above, so nothing was deployed. Run this again.")
            return now == shown
    try:
        return _probe_and_deploy(extra, recheck)
    finally:
        temp = os.path.join(data_dir(), CLI_DEPLOY_FILE)
        if os.path.exists(temp):
            os.remove(temp)


def _probe_and_deploy(extra, recheck=None):
    step("Running probe (dry run)...")
    result = run(["create.py", "--probe"] + extra)
    if result.returncode != 0:
        error("Probe failed - fix the errors above before deploying.")
        return False

    print()
    if not ask_yn("Deploy to Tunarr?", default="n"):
        warn("Deploy cancelled.")
        return False
    if recheck and not recheck():
        return False

    step("Deploying channels...")
    result = run(["create.py"] + extra)
    if result.returncode == EXIT_PARTIAL:
        error("Some channels failed - they are named in the output above. The others were deployed.")
        return True
    if result.returncode != 0:
        error("Deploy did not finish cleanly - some channels may be missing. See the output above.")
        return False

    success("Channels deployed.")
    return True


def is_collection_channel(ch):
    return any(isinstance(item, dict) and "collection" in item for item in ch.get("content", []))


def offer_collections_pipeline(server=None):
    """Offer to append Plex collections to channels.json inside the AI/No-AI pipeline.
    Collection channels are Plex channels, so a run for another server doesn't offer it."""
    if server not in (None, "plex"):
        print(f"\n{DIM}Plex collections can't be added to a "
              f"{channel_engine.SERVER_NAMES.get(server, server)} run — skipping.{RESET}")
        return
    data = load_channels_json()
    max_ch = 0
    channel_count = 0
    if data and "channels" in data:
        ai_channels = [ch for ch in data["channels"] if not is_collection_channel(ch)]
        nums = [ch.get("number", 0) for ch in ai_channels]
        max_ch = max(nums) if nums else 0
        channel_count = len(ai_channels)

    if max_ch:
        suggested_base = ((max_ch // 10) + 1) * 10
        print(f"\n{DIM}channels.json: {channel_count} channels, highest #{max_ch} — collections would start at #{suggested_base}{RESET}")
    else:
        suggested_base = 80

    if not ask_yn("Include Plex collections as channels?", default="n"):
        return

    base      = ask("Start collection channels at number", str(suggested_base))
    min_items = ask("Skip collections with fewer than N items", "3")
    condense  = ask_yn(
        "Skip collections whose name already matches an existing channel? (--condense)",
        default="n",
    )

    cmd = ["generate_from_collections.py", "--apply", "--base", base, "--min-items", min_items]
    if condense:
        cmd.append("--condense")

    step("Fetching collections from Plex...")
    result = run(cmd)
    if result.returncode != 0:
        error("Collection generation failed — continuing without collections.")


def offer_images_pipeline():
    """Offer to fetch images post-deploy — applies directly, no dry-run preview."""
    if ask_yn("\nFetch channel images from TMDB?", default="n"):
        step("Fetching images...")
        run(["fetch_images.py", "--apply"])


def offer_plex_sync():
    if ask_yn("\nSync channels to Plex DVR?", default="y"):
        step("Syncing Plex...")
        run(["sync_plex.py"])
        print(f"""
{BOLD}Plex tip:{RESET} If channels aren't showing up in the Plex guide, the easiest fix is to
delete the Tunarr DVR in Plex and re-add it — Plex will re-import all channels fresh.

  Plex Settings → Live TV & DVR → (your Tunarr device) → Delete → Add device again.
""")
    input(f"{DIM}Press Enter to return to the main menu...{RESET}")


# ── Prompt generator ──────────────────────────────────────────────────────────

def generate_prompt():
    """Build prompt_for_llm.md from PROMPT.md, injecting user preferences if provided."""
    prompt_path = os.path.join(SCRIPT_DIR, "PROMPT.md")
    out_path = os.path.join(data_dir(), "prompt_for_llm.md")

    with open(prompt_path, encoding="utf-8") as f:
        base = f.read()

    print()
    target = input(
        f"How many channels do you want? {DIM}(rule of thumb: ~1 per 15–20 titles — press Enter to skip){RESET}\n"
        f"> "
    ).strip()
    if target:
        base = base.replace("{TARGET}", target)

    prefs = input(
        f"\nAny specific channels or themes you want?\n"
        f"{DIM}e.g. Batman, Documentaries, 90s, TGIF, Cartoons — press Enter to skip{RESET}\n"
        f"> "
    ).strip()

    if prefs:
        injection = (
            "\n## User Preferences\n\n"
            "The user has specifically requested the following channels or themes. "
            "Treat these as high-priority — if the library has enough content to support them, "
            "they must appear in the output:\n\n"
            f"{prefs}\n"
        )
        base = base.replace("## Channel Numbering Scheme", injection + "\n## Channel Numbering Scheme")

    with open(out_path, "w", encoding="utf-8") as f:
        f.write(base)

    success("Prompt written to prompt_for_llm.md")
    return out_path


# ── Workflows ─────────────────────────────────────────────────────────────────

def workflow_ai():
    header("AI Path")

    saved = read_saved_channels()
    if saved is None:
        return

    step("Exporting Plex library...")
    result = run(["export.py"] + server_args())
    if result.returncode != 0:
        error("Export failed.")
        return
    server = session_server()
    # The LLM output is saved over channels.json: park the other server's channels in
    # the sidecar until they are back in it, so a failed import or Ctrl+C can't lose them.
    kept = kept_for(server)
    if kept is None:
        return
    if kept:
        channel_engine.park_kept_channels(_record_path(), kept)
    saved = saved + channel_engine.read_kept_sidecar(_record_path())

    print()
    generated_path = generate_prompt()

    csv_path      = os.path.join(data_dir(), "plex_library.csv")
    channels_path = os.path.join(data_dir(), "channels.json")

    print(f"""
{BOLD}Manual step - paste into your LLM{RESET}

  1. Open {CYAN}{generated_path}{RESET} and copy the whole file.

  2. Use the largest model available - Claude Opus, Gemini Pro/Ultra, GPT-4o.
     Speed-optimized models (Flash, Mini, Lite) tend to produce incomplete results
     on a task this size.

  3. Send using one of:

     {BOLD}Option A (recommended):{RESET} attach {CYAN}{csv_path}{RESET} as a file.
     The LLM reads it as structured data - more accurate, uses less context.

     {BOLD}Option B (works everywhere):{RESET} paste the full contents of the CSV
     directly after the prompt.

  4. Save the output (one channel per line) as:
     {CYAN}{channels_path}{RESET}
""")
    if data_dir() == "/data":
        print("  (Running in Docker: /data is the folder you mounted there, ./data in the "
              "README's example.)\n")

    input(f"{BOLD}Press Enter when channels.json is ready...{RESET}")

    if not os.path.exists(channels_path):
        error("channels.json not found - aborting.")
        return

    if not validate_and_fix_channels_json(channels_path):
        return
    if kept:
        restore_kept_channels(kept)
    if not number_around_unrecorded(server, saved, kept):
        return

    offer_collections_pipeline(server)

    scope = confirm_deploy_scope(server)
    if probe_and_deploy(extra_args=scope, server=server, recorded=saved):
        offer_images_pipeline()
        offer_plex_sync()


def workflow_no_ai():
    header("No-AI Path")

    saved = read_saved_channels()
    if saved is None:
        return

    step("Exporting Plex library...")
    result = run(["export.py"] + server_args())
    if result.returncode != 0:
        error("Export failed.")
        return

    step("Generating channels from metadata...")
    result = run(["generate_no_ai.py"] + server_args())
    if result.returncode != 0:
        error("Generation failed.")
        return
    server = session_server()

    offer_collections_pipeline(server)

    scope = confirm_deploy_scope(server)
    if probe_and_deploy(extra_args=scope, server=server, recorded=saved):
        offer_images_pipeline()
        offer_plex_sync()


def workflow_collections():
    header("Collections Path")

    data = load_channels_json()
    max_ch = 0
    channel_count = 0
    if data and "channels" in data:
        ai_channels = [ch for ch in data["channels"] if not is_collection_channel(ch)]
        nums = [ch.get("number", 0) for ch in ai_channels]
        max_ch = max(nums) if nums else 0
        channel_count = len(ai_channels)

    if max_ch:
        suggested_base = ((max_ch // 10) + 1) * 10
        suggested_base = max(suggested_base, 80)
        print(f"{DIM}Current channels.json: {channel_count} channels, highest #{max_ch}{RESET}\n")
    else:
        suggested_base = 80

    base      = ask("Start collection channels at number", str(suggested_base))
    min_items = ask("Skip collections with fewer than N items", "3")
    condense  = ask_yn(
        "Skip collections whose name already matches an existing channel? (--condense)",
        default="n",
    )

    cmd = ["generate_from_collections.py", "--apply", "--base", base, "--min-items", min_items]
    if condense:
        cmd.append("--condense")

    step("Fetching collections from Plex...")
    result = run(cmd)
    if result.returncode != 0:
        error("Collection generation failed.")
        return

    # Collection channels are Plex channels: this is a Plex run, whatever --server says.
    saved = data["channels"] if data and "channels" in data else []
    if probe_and_deploy(extra_args=["--from", base], server="plex", recorded=saved):
        offer_images_pipeline()
        offer_plex_sync()


def fetch_images_standalone():
    """Standalone image fetch — dry run preview then confirm."""
    step("Previewing image changes (dry run)...")
    result = run(["fetch_images.py"])
    if result.returncode != 0:
        error("Fetch failed.")
        return
    print()
    if ask_yn("Apply image updates to Tunarr?", default="n"):
        run(["fetch_images.py", "--apply"])


# ── Main menu ─────────────────────────────────────────────────────────────────

def main_menu():
    while True:
        header("Main Menu")
        print("  1) AI path         — export → LLM → deploy")
        print("  2) No-AI path      — auto-generate → deploy")
        print("  3) Collections     — sync Plex collections → deploy")
        print()
        print("  i) Fetch channel images from TMDB")
        print("  s) Sync channels to Plex DVR")
        print(f"\n  {DIM}q) Quit{RESET}\n")

        choice = input("Choice: ").strip().lower()

        if choice == "1":
            workflow_ai()
        elif choice == "2":
            workflow_no_ai()
        elif choice == "3":
            workflow_collections()
        elif choice == "i":
            fetch_images_standalone()
        elif choice == "s":
            step("Syncing Plex...")
            run(["sync_plex.py"])
        elif choice in ("q", ""):
            print(f"\n{DIM}Bye.{RESET}\n")
            sys.exit(0)
        else:
            warn("Unknown option.")


# ── Entry point ───────────────────────────────────────────────────────────────

def main():
    global SERVER
    # add_help=False + parse_known_args: any other argument (even --help) is ignored and
    # the menu runs, as it always did.
    parser = argparse.ArgumentParser(description="Interactive Programmarr pipeline", add_help=False)
    parser.add_argument("--server", choices=channel_engine.SERVER_TYPES, default=None,
                        help="Media server this session's channels play from (default: "
                             "Jellyfin when it's the only server set up, else Plex).")
    SERVER = parser.parse_known_args()[0].server
    if not os.path.isdir(data_dir()):
        error(f"PROGRAMMARR_DATA is {data_dir()}, which isn't a folder. Point it at your "
              f"Programmarr data folder.")
        sys.exit(1)
    config_path = os.path.join(data_dir(), "config.json")
    if not os.path.exists(config_path):
        setup_config()
    main_menu()


if __name__ == "__main__":
    main()
