#!/usr/bin/env python3
"""Agent controller: thin process supervisor for sijba project sessions.

Owns the registry (registry.py), the plugin catalog (catalog.py), and one
dedicated "controller" control channel on sijba Core. Its only real job is
*starting* things: for every `active` registry entry it keeps its plugin's
process running, always restarting it with crash-loop backoff on
unexpected exit — a controller reboot and a mid-run crash are handled by
the exact same ensure_running() loop, no special-casing.

A `kind: git`/`kind: docker` plugin (e.g. cursor — see catalog.py) is a
catalog entry fetched once at `add` time and run as its own process. Those
processes are self-registering (their own WebSocket connection, own channel)
and self-managing for /archive and /pause — they write their own registry
status and exit with a reserved code (exit_codes.py) before the controller
ever notices. A `kind: local` plugin (e.g. claude-remote-control) is just a local
command kept alive inside a tmux session. Global commands
(`controller archive <name>`, ...) go through the same registry +
backoff-loop state via `_intentional_stop`, so a controller-initiated stop
is never mistaken for a crash.

Environment variables
----------------------
SIJBA_URL, SIJBA_TOKEN                same as any sijba plugin
REGISTRY_FILE, WORKSPACE_ROOTS         see registry.py
CATALOG_FILE, PLUGINS_DIR              see catalog.py
APIS_FILE                              see apis.py — a project whose registry
    entry names an "api" gets that API's URL/key injected as
    AI_API_URL/AI_API_KEY/AI_API_NAME at spawn time (catalog api= is only
    the default when adding a project).
LLM_API_URL, LLM_API_KEY, LLM_MODEL, LLM_FORMAT   optional — same shape as
    plugins-builtin/router/main.py. If LLM_API_KEY is unset, free text that
    doesn't match an exact command just gets the command list back.
"""
from __future__ import annotations

import asyncio
import collections
import json
import os
import re
import shlex
import signal
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

import websockets

import apis
import catalog
import handoff
import registry
import selfupdate
from exit_codes import EXIT_ARCHIVED, EXIT_PAUSED

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

SIJBA_URL = os.environ.get("SIJBA_URL", "")
if not SIJBA_URL:
    print("ERROR: SIJBA_URL environment variable required (e.g. wss://<account>.sijba.eu)", file=sys.stderr)
    sys.exit(1)

SIJBA_TOKEN = os.environ.get("SIJBA_TOKEN", "")
# Running one controller per host means each needs its own
# plugin_id/channel_id/trigger, or the sijba server can't tell them apart
# (last one to register a given channel_id wins) — so the default already
# bakes in the short hostname rather than a bare "controller" that only
# works for a single-host setup. Override CONTROLLER_NAME directly for a
# friendlier trigger word (e.g. "controller-prod") if the hostname is ugly.
CONTROLLER_NAME = os.environ.get("CONTROLLER_NAME") or f"controller-{socket.gethostname().split('.')[0]}"
PLUGIN_ID = os.environ.get("PLUGIN_ID", CONTROLLER_NAME)
CHANNEL_ID = CONTROLLER_NAME
PYTHON = sys.executable


BACKOFF_BASE = 5.0
BACKOFF_MAX = 300.0
BACKOFF_RESET_AFTER = 60.0  # stayed up this long -> next failure starts back at BACKOFF_BASE

LLM_API_URL = os.environ.get("LLM_API_URL", "https://openrouter.ai/api/v1").rstrip("/")
LLM_API_KEY = os.environ.get("LLM_API_KEY", "")
LLM_MODEL = os.environ.get("LLM_MODEL", "openai/gpt-4o-mini")
LLM_FORMAT = os.environ.get("LLM_FORMAT", "openai").lower()

if not SIJBA_TOKEN:
    print("ERROR: SIJBA_TOKEN environment variable required", file=sys.stderr)
    sys.exit(1)

_LOG_BUFFER: collections.deque[str] = collections.deque(maxlen=200)


def _log(msg: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    line = f"{ts} [controller] {msg}"
    _LOG_BUFFER.append(line)
    print(line, flush=True)


def _age(ts: float) -> str:
    """Human-readable age of a unix timestamp, e.g. "3h ago" — used to show
    when a project's status last changed, so a stale archived entry (which
    silently blocks re-adding under the same name) is visible instead of
    just sitting there invisibly."""
    delta = time.time() - ts
    if delta < 60:
        return "just now"
    if delta < 3600:
        return f"{int(delta // 60)}m ago"
    if delta < 86400:
        return f"{int(delta // 3600)}h ago"
    return f"{int(delta // 86400)}d ago"


# ---------------------------------------------------------------------------
# Process supervision
# ---------------------------------------------------------------------------

_procs: dict[str, asyncio.subprocess.Process] = {}
_supervisors: dict[str, asyncio.Task] = {}
_intentional_stop: dict[str, str] = {}  # name -> "archived" | "paused" | "removed", set right before killing
_restart_requested: set[str] = set()     # stopped by `pull` / `describe` to respawn at once, no backoff

# kind:local wraps a full-screen terminal UI (tmux) whose raw ANSI screen
# redraws are noise in the shared journal (see `quiet` in _spawn) — but
# DEVNULL swallowed that unconditionally, including the one plain-text line
# that would've explained a crash. Captured to a file instead, per project,
# overwritten on every (re)spawn — ensure_running() tails it into the crash
# log line when a spawn dies fast enough that a screen was never drawn.
_LOCAL_LOG_DIR = Path(__file__).parent / "_logs"
_ANSI_RE = re.compile(rb"\x1b(?:\[[0-9;?]*[a-zA-Z]|\][^\x07]*\x07|[()][A-Za-z0-9]|[=>])")


def _local_log_path(name: str) -> Path:
    return _LOCAL_LOG_DIR / f"{name}.log"


def _tail_local_log(name: str, max_bytes: int = 4000) -> str:
    """Best-effort, ANSI-stripped tail of a kind:local child's captured pty
    output, for surfacing in a crash log line. A fast crash rarely gets far
    enough to draw a screen, so what's left is usually just the plain-text
    error that actually explains why."""
    try:
        data = _local_log_path(name).read_bytes()[-max_bytes:]
    except FileNotFoundError:
        return ""
    text = _ANSI_RE.sub(b"", data).decode("utf-8", "replace")
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    return " | ".join(lines[-8:])


def _dynamic_env(name: str, entry: dict) -> dict:
    """The subset of a spawn's env that's computed fresh per (re)spawn,
    as opposed to inherited straight from the controller's own os.environ.
    Kept separate from _spawn_env's merged dict because kind:local needs
    this list on its own — see the tmux `-e` note in _spawn_command."""
    return {
        "SIJBA_URL": SIJBA_URL,
        "SIJBA_TOKEN": SIJBA_TOKEN,
        "PROJECT_NAME": name,
        "WORK_DIR": entry["path"],
        "REGISTRY_FILE": str(registry.REGISTRY_FILE),
        # channel hint: what this project is about (see `describe`)
        "PROJECT_DESCRIPTION": entry.get("description", ""),
    }


def _spawn_env(name: str, entry: dict) -> dict:
    """Env vars common to every plugin kind."""
    env = dict(os.environ)
    env.update(_dynamic_env(name, entry))
    # kind:local wraps its command in tmux inside a `script`-provided pty
    # (see _spawn_command) — tmux's client needs $TERM to look up a
    # terminfo entry to even initialize, and a controller with no
    # controlling terminal of its own (e.g. run under systemd, unlike an
    # ad-hoc shell launch that happens to inherit one) has no TERM at all.
    # Without this, tmux fails silently (stdout/stderr are DEVNULL'd for
    # this kind) with "open terminal failed: terminal does not support
    # clear" and the whole thing crash-loops forever on exit=0.
    env.setdefault("TERM", "xterm-256color")
    return env


async def ensure_fetched(plugin_name: str, plugin: dict) -> None:
    """One-time fetch for a plugin's code. Runs at `add` time, not on
    every (re)spawn — a crash-loop shouldn't hammer git/docker on every
    retry, and it keeps fetch failures a distinct, immediately-reported
    error instead of getting lost in the backoff loop's log spam."""
    if plugin["kind"] == "git":
        dest = catalog.PLUGINS_DIR / plugin_name
        if dest.exists():
            cmd = ["git", "-C", str(dest), "pull"]
        else:
            dest.parent.mkdir(parents=True, exist_ok=True)
            cmd = ["git", "clone"]
            if plugin.get("ref"):
                cmd += ["--branch", plugin["ref"]]
            cmd += [plugin["url"], str(dest)]
        proc = await asyncio.create_subprocess_exec(*cmd)
        code = await proc.wait()
        if code != 0:
            raise RuntimeError(f"git fetch failed for {plugin_name!r} (exit {code})")
        if not (dest / "main.py").exists():
            raise RuntimeError(f"{plugin_name!r}: expected {dest / 'main.py'} (git plugin convention)")
    elif plugin["kind"] == "docker":
        proc = await asyncio.create_subprocess_exec(
            "docker", "pull", plugin["image"],
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        code = await proc.wait()
        if code != 0:
            # A locally-built-only image (`docker build -t foo .`, never
            # pushed anywhere) has no registry to pull from and always
            # fails here — that's expected for a single-host setup, not a
            # real fetch failure. Only error out if the image isn't
            # present locally either, so a genuinely wrong/missing image
            # name still fails loudly at `add` time instead of crash-
            # looping on every spawn.
            inspect = await asyncio.create_subprocess_exec(
                "docker", "image", "inspect", plugin["image"],
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
            )
            if await inspect.wait() != 0:
                raise RuntimeError(f"docker pull failed for {plugin_name!r} (exit {code}) and no local image found")


_plugin_sync_locks: dict[str, asyncio.Lock] = {}
_plugin_synced_at: dict[str, float] = {}
PLUGIN_SYNC_MIN_INTERVAL = 60.0


async def sync_git_plugin(plugin_name: str, plugin: dict) -> None:
    """Called when a project's supervisor *starts* (controller boot, restore,
    add) - not on every crash-loop retry. ensure_fetched() alone only runs at
    `add` time, so a plugin dir that was never cloned (registry/catalog edited
    by hand, _plugins/ wiped) or a plugin repo that moved on stayed stale until
    someone re-ran `add`. Missing -> clone; present -> best-effort ff-only pull
    (a failed pull just logs and keeps running the code that's already there).
    Serialised per plugin so several projects booting at once don't fight over
    the same git index."""
    if plugin["kind"] != "git":
        return
    lock = _plugin_sync_locks.setdefault(plugin_name, asyncio.Lock())
    async with lock:
        dest = catalog.PLUGINS_DIR / plugin_name
        if not (dest / "main.py").exists():
            _log(f"plugin {plugin_name!r}: not present at {dest} - fetching")
            await ensure_fetched(plugin_name, plugin)
            _plugin_synced_at[plugin_name] = time.time()
            return
        if time.time() - _plugin_synced_at.get(plugin_name, 0) < PLUGIN_SYNC_MIN_INTERVAL:
            return
        proc = await asyncio.create_subprocess_exec(
            "git", "-C", str(dest), "pull", "--ff-only", "-q",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await proc.communicate()
        _plugin_synced_at[plugin_name] = time.time()
        if proc.returncode != 0:
            _log(f"plugin {plugin_name!r}: git pull failed (exit {proc.returncode}) - "
                 f"running existing checkout: {err.decode(errors='replace').strip()[:200]}")

def _pick_project_api(plugin: dict, explicit: Optional[str] = None) -> Optional[str]:
    """Which apis.json name a new project should store.

    `--api` wins (`none` clears). Else the catalog plugin's default, if
    still registered. Else — only when the catalog opts in with a truthy
    default — the sole registered API, or the first alphabetically.
    Plugins with `api: null` (cursor, claude, …) get nothing unless
    `--api` was passed.
    """
    if explicit is not None:
        return None if explicit.lower() == "none" else explicit
    default = plugin.get("api")
    if not default:
        return None
    if apis.get(default):
        return default
    names = sorted(apis.list_apis())
    return names[0] if names else None


def _project_api_name(entry: dict, plugin: Optional[dict] = None) -> Optional[str]:
    """Live API binding for a project. Project field wins; if the key is
    absent (pre-migration), fall back to the catalog default."""
    if "api" in entry:
        return entry.get("api")
    return (plugin or {}).get("api")


def _resolve_api_env(entry: dict, plugin: Optional[dict] = None) -> dict:
    """Resolve the project's apis.py name to AI_API_* env vars — fresh on
    every spawn so rotating a key in apis.json takes effect on the next
    restart, no re-add needed. Silently empty if the project has no api,
    or the name isn't registered — a plugin that needs an API should treat
    a blank AI_API_KEY as a real config error and say so itself, same as
    SIJBA_TOKEN's own "required" checks."""
    api_name = _project_api_name(entry, plugin)
    if not api_name:
        return {}
    api_entry = apis.get(api_name)
    if api_entry is None:
        _log(f"project references unknown api {api_name!r} — see 'apis list'")
        return {}
    return {
        "AI_API_NAME": api_name,
        "AI_API_URL": api_entry["url"],
        "AI_API_KEY": api_entry.get("key", ""),
    }


def _spawn_command(name: str, entry: dict, plugin: dict) -> tuple[list[str], dict, str]:
    """Build (argv, env, cwd) for this project, dispatched on its plugin's kind."""
    if "path" in entry and not Path(entry["path"]).is_absolute():
        # Belt-and-suspenders for a hand-edited (or pre-fix) registry.json:
        # registry.add() now rejects relative paths at write time, but if
        # one still gets in here, fail loudly into the crash-log instead of
        # letting kind:local's `tmux -c <relative path>` silently resolve
        # against the tmux server's own frozen cwd (observed live: landed
        # in $HOME, where `claude` then refused to run at all).
        raise RuntimeError(f"{name}: project path {entry['path']!r} is not absolute — fix registry.json")
    env = _spawn_env(name, entry)
    env.update(_resolve_api_env(entry, plugin))
    # Catalog-level, per-plugin overrides (e.g. cursor's CURSOR_CMD pointing
    # at an absolute path) — kept out of the shared EnvironmentFile, which
    # every plugin kind inherits via _spawn_env's dict(os.environ), so a
    # knob one plugin needs doesn't leak into all the others. Applied after
    # the api= resolution so an explicit plugin.env entry can still override
    # e.g. AI_API_URL for a one-off if it ever needs to.
    env.update(catalog.expand_env(plugin.get("env")))
    controller_dir = str(Path(__file__).parent)
    if plugin["kind"] == "git":
        entry_point = catalog.PLUGINS_DIR / entry["plugin"] / "main.py"
        return [PYTHON, str(entry_point)], env, controller_dir
    if plugin["kind"] == "docker":
        cmd = [
            "docker", "run", "--rm", "--name", f"sijba-{name}",
            "-v", f"{entry['path']}:/work",
            "-v", f"{registry.REGISTRY_FILE}:/registry.json",
            "-e", f"SIJBA_URL={SIJBA_URL}", "-e", f"SIJBA_TOKEN={SIJBA_TOKEN}",
            "-e", f"PROJECT_NAME={name}", "-e", "WORK_DIR=/work",
            "-e", f"PROJECT_DESCRIPTION={entry.get('description', '')}",
            "-e", "REGISTRY_FILE=/registry.json",
        ]
        for key, val in {**_resolve_api_env(entry, plugin), **plugin.get("env", {})}.items():
            cmd += ["-e", f"{key}={val}"]
        cmd.append(plugin["image"])
        # Env vars for a container go via -e above, not the docker CLI's own env.
        return cmd, dict(os.environ), controller_dir
    if plugin["kind"] == "local":
        # No fetch step — just a locally-installed command, run in the
        # project's own directory, inside a named tmux session rather than
        # a bare pty: some commands need a real terminal (e.g. `claude
        # --remote-control` explicitly wants an *interactive* session), and
        # wrapping in tmux means a human can also `tmux attach -t
        # sijba-<name>` later, not just watch via whatever the command
        # itself pairs with. `-A` creates-or-attaches, so a restart after a
        # crash reattaches to a stray session instead of erroring. tmux
        # still needs *something* that looks like a terminal to attach
        # from and we have none (headless service) — `script -qc` fakes
        # one. Either way script's own exit stays tied to the session's
        # actual lifetime, so crash-loop backoff still sees it right.
        argv = [part.format(name=name, work_dir=entry["path"]) for part in plugin["command"]]
        session_name = f"sijba-{name}"
        inner = " ".join(shlex.quote(a) for a in argv)
        # `env=env` on the subprocess call below only sets the environment
        # of the `script`/`tmux` *client* process — a brand-new pane's own
        # environment instead comes from the tmux *server*'s global
        # environment, frozen at whatever it was when that long-running
        # server process first started (e.g. this morning, for the very
        # first kind:local session) — the client's current env at
        # new-session time is NOT what a fresh pane inherits, contrary to
        # what you'd expect from a plain fork/exec. Found live: a plugin
        # needing AI_API_KEY (added to the catalog/apis registry long after
        # the tmux server was already running for other projects) got a
        # completely empty AI_API_KEY in its pane despite it being right
        # there in `env`. Explicit `-e KEY=VALUE` per var (tmux >= 3.2)
        # sets that session's own environment directly, bypassing the
        # server's stale global one — only the per-spawn dynamic vars need
        # this, not all of `env`, since everything else already matches
        # what the server captured at its own start (the controller's own
        # os.environ doesn't change at runtime).
        dynamic_env = {
            **_dynamic_env(name, entry),
            **_resolve_api_env(entry, plugin),
            **catalog.expand_env(plugin.get("env")),
        }
        env_flags = " ".join(f"-e {shlex.quote(f'{k}={v}')}" for k, v in dynamic_env.items())
        tmux_cmd = (
            f"tmux new-session -A -s {shlex.quote(session_name)} {env_flags} "
            f"-c {shlex.quote(entry['path'])} {inner}"
        )
        return ["script", "-qc", tmux_cmd, "/dev/null"], env, entry["path"]
    raise RuntimeError(f"unknown plugin kind {plugin['kind']!r}")


async def _spawn(name: str, entry: dict) -> asyncio.subprocess.Process:
    plugin = catalog.get(entry["plugin"])
    if plugin is None:
        raise RuntimeError(f"catalog has no plugin {entry['plugin']!r}")
    argv, env, cwd = _spawn_command(name, entry, plugin)
    # kind:local wraps a full-screen terminal UI (tmux) — its raw ANSI
    # screen redraws are noise in the shared journal, not useful for
    # troubleshooting. The actual interaction happens via `tmux attach` or
    # whatever the command itself pairs with, not here. Captured to a file
    # (see _LOCAL_LOG_DIR) instead of DEVNULL so a crash still has something
    # to show — ensure_running() tails it on fast exits.
    quiet = plugin["kind"] == "local"
    log_file = None
    if quiet:
        _LOCAL_LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file = open(_local_log_path(name), "wb")
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            cwd=cwd,
            env=env,
            # git/docker plugins inherit stdout/stderr (None) — one combined
            # journal stream, each line already prefixed with the project
            # name by the plugin's own _log(). kind:local gets the capture
            # file instead, stderr merged into the same stream.
            stdout=log_file if quiet else None,
            stderr=asyncio.subprocess.STDOUT if quiet else None,
        )
    finally:
        if log_file is not None:
            log_file.close()
    _procs[name] = proc
    _log(f"{name}: started (pid={proc.pid}, plugin={entry['plugin']})")
    return proc


async def ensure_running(name: str) -> None:
    """Supervises one project: (re)spawn while registry status is 'active',
    with crash-loop backoff on unexpected exit. Same function for first
    start, controller-reboot start, and post-crash restart."""
    backoff = BACKOFF_BASE
    first_spin = True
    while True:
        entry = registry.get(name)
        if entry is None or entry.get("status") != "active":
            _supervisors.pop(name, None)
            return

        started_at = time.time()
        try:
            plugin = catalog.get(entry["plugin"])
            if plugin is not None and plugin["kind"] == "git":
                dest_main = catalog.PLUGINS_DIR / entry["plugin"] / "main.py"
                # pull once when the supervisor starts; on crash retries only
                # re-fetch if the checkout has gone missing (no git hammering)
                if first_spin or not dest_main.exists():
                    await sync_git_plugin(entry["plugin"], plugin)
            first_spin = False
            proc = await _spawn(name, entry)
            code = await proc.wait()
        except Exception as exc:
            # Anything unexpected here — not just ENOENT — must still fall
            # through to the crash-bucket backoff-and-retry below. This was
            # previously scoped to just FileNotFoundError, so any other
            # exception (a bad env var, a transient OSError, ...) fell
            # through the bottom of the try without setting `code`, killing
            # this supervisor asyncio.Task outright with no log line and no
            # respawn — found live: a project's supervisor task vanished
            # silently mid-session with nothing in the log to show why.
            _log(f"{name}: failed to spawn/run: {exc!r}")
            code = None
        finally:
            _procs.pop(name, None)

        uptime = time.time() - started_at

        stop_reason = _intentional_stop.pop(name, None)
        if stop_reason is not None:
            _log(f"{name}: stopped ({stop_reason}, exit={code})")
            _supervisors.pop(name, None)
            return
        if name in _restart_requested:
            _restart_requested.discard(name)
            _log(f"{name}: restarting on request (exit={code})")
            backoff = BACKOFF_BASE
            continue
        if code == EXIT_ARCHIVED:
            _log(f"{name}: self-archived (exit={code})")
            _supervisors.pop(name, None)
            return
        if code == EXIT_PAUSED:
            _log(f"{name}: self-paused (exit={code})")
            _supervisors.pop(name, None)
            return

        # Unplanned exit -> crash-loop backoff. Re-check status each spin so
        # a concurrent archive/remove during the sleep still takes effect.
        backoff = BACKOFF_BASE if uptime >= BACKOFF_RESET_AFTER else min(backoff * 2, BACKOFF_MAX)
        detail = ""
        plugin = catalog.get(entry["plugin"])
        if plugin is not None and plugin["kind"] == "local":
            tail = _tail_local_log(name)
            if tail:
                detail = f" — {tail}"
        _log(f"{name}: crashed (exit={code}, uptime={uptime:.0f}s){detail} — restart in {backoff:.0f}s")
        await asyncio.sleep(backoff)


async def terminate_all_children() -> None:
    """Stop every process this controller currently supervises, called on
    clean shutdown. Deliberately does NOT touch tmux sessions kind:local
    processes run inside (only the `script`/`tmux attach` wrapper client
    dies) — those persist on the tmux server and the next controller's `-A`
    reattaches. Without this, a restarted controller has no record of the
    previous instance's children, so they're never terminated: found live,
    two `cursor`-kind subprocesses (each holding its own websocket
    connection, so each still handling messages) were left running as
    orphans for a full day after a routine restart, double-replying on
    their channels the whole time."""
    procs = [p for p in _procs.values() if p.returncode is None]
    for proc in procs:
        proc.terminate()
    for proc in procs:
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            proc.kill()


def start_supervising(name: str) -> None:
    if name in _supervisors:
        return
    _supervisors[name] = asyncio.create_task(ensure_running(name))


async def stop_process(name: str, reason: str) -> None:
    """Controller-initiated stop (as opposed to the session archiving/pausing
    itself) — mark intentional so the supervisor loop doesn't treat the exit
    as a crash, then terminate the child if one is running."""
    _intentional_stop[name] = reason
    proc = _procs.get(name)
    if proc and proc.returncode is None:
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=10)
        except asyncio.TimeoutError:
            proc.kill()
    # else: nothing in _procs (e.g. mid-backoff-sleep) — nothing to
    # terminate there, but the supervisor loop will see the flag on its
    # next spin.

    # kind:local wraps its command in a named tmux session (see
    # _spawn_command) so it survives detach and is attachable independently
    # — but that means killing the client above (the `script`-wrapped tmux
    # attach we actually hold a handle to) only detaches it. The session,
    # and whatever's still running inside it, persists on the tmux server
    # until explicitly killed. Harmless no-op for git/docker plugins, which
    # never created a session with this name.
    try:
        kill_proc = await asyncio.create_subprocess_exec(
            "tmux", "kill-session", "-t", f"sijba-{name}",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await kill_proc.wait()
    except FileNotFoundError:
        pass


async def _run(*cmd: str) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await proc.communicate()
    return proc.returncode, out.decode(errors="replace").strip()


async def _plugin_revision(plugin_name: str, plugin: dict) -> str:
    """Short commit (git) or image id (docker) of what a plugin currently runs."""
    if plugin["kind"] == "git":
        code, out = await _run("git", "-C", str(catalog.PLUGINS_DIR / plugin_name), "rev-parse", "--short", "HEAD")
    elif plugin["kind"] == "docker":
        code, out = await _run("docker", "image", "inspect", "-f", "{{.Id}}", plugin["image"])
        out = out.removeprefix("sha256:")[:12]
    else:
        return ""
    return out if code == 0 else ""


async def _update_plugin(plugin_name: str, plugin: dict) -> tuple[str, str, str]:
    """Fetch the newest code for one catalog plugin -> (before, after, error)."""
    before = await _plugin_revision(plugin_name, plugin)
    error = ""
    if plugin["kind"] == "git" and not (catalog.PLUGINS_DIR / plugin_name / "main.py").exists():
        try:
            await ensure_fetched(plugin_name, plugin)
        except RuntimeError as exc:
            error = str(exc)
    elif plugin["kind"] == "git":
        code, out = await _run("git", "-C", str(catalog.PLUGINS_DIR / plugin_name), "pull", "--ff-only", "-q")
        error = "" if code == 0 else (out[:200] or f"git pull exit {code}")
    elif plugin["kind"] == "docker":
        code, out = await _run("docker", "pull", "-q", plugin["image"])
        error = "" if code == 0 else (out[:200] or f"docker pull exit {code}")
    _plugin_synced_at[plugin_name] = time.time()
    return before, await _plugin_revision(plugin_name, plugin), error


# Set by ControllerClient.run_forever: asks the main loop to shut down cleanly (children are
# terminated first); systemd's Restart=always then starts the new code.
_shutdown_hook: Optional[Callable[[], None]] = None


async def cmd_self_update(check_only: bool = False) -> str:
    """`update`: install the latest GitHub release over this directory and restart. `update --check`:
    only report. Exact syntax only (never an LLM tool): it runs whatever the release now contains."""
    message, changed = await selfupdate.update(Path(__file__).parent, apply=not check_only)
    if not changed:
        return message
    if _shutdown_hook is None or not os.environ.get("INVOCATION_ID"):
        return message + "\nRestart the controller to run the new code (it is not running under systemd)."
    asyncio.get_running_loop().call_later(3, _shutdown_hook)
    return message + "\nRestarting in 3 s; systemd starts the new code (projects reconnect on their own)."


async def restart_project(name: str) -> bool:
    """Stop a running project so its supervisor respawns it right away on the
    current plugin code. False if nothing was running (a supervisor in its
    backoff sleep picks up the new code on its next spawn anyway)."""
    proc = _procs.get(name)
    if not proc or proc.returncode is not None:
        return False
    _restart_requested.add(name)
    proc.terminate()
    try:
        await asyncio.wait_for(proc.wait(), timeout=10)
    except asyncio.TimeoutError:
        proc.kill()
    return True


async def cmd_describe(name: str, description: Optional[str] = None) -> str:
    """Show / set what a project is about. Plugins use it as their channel hint
    — the router tells channels apart by it — so a change restarts the project
    to re-register the channel with the new text."""
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    if description is None:
        return f"{name}: {entry.get('description') or '(no description — the plugin falls back to the README.md)'}"
    description = description.strip()
    if description in ("-", '""', "''"):
        description = ""
    registry.set_description(name, description)
    restarted = await restart_project(name)
    return (f"{name}: description {'set' if description else 'cleared'}"
            + (" — channel re-registered." if restarted else " — used on the next start."))


async def cmd_pull(target: Optional[str] = None) -> str:
    """`pull`: update every catalog plugin, restart the active projects whose
    plugin actually changed. `pull <plugin>`: just that catalog entry and its
    projects. `pull <project>`: that project's plugin, restart only it."""
    plugins = catalog.list_plugins()
    active = registry.list_projects(status="active")
    only: Optional[set[str]] = None
    if not target:
        names = sorted(plugins)
    elif target in plugins:
        names = [target]
    elif registry.get(target):
        names, only = [registry.get(target)["plugin"]], {target}
    else:
        return f"No catalog entry or project named {target!r}. See `catalog list` / `list`."
    lines = []
    for plugin_name in names:
        plugin = plugins.get(plugin_name)
        if plugin is None:
            lines.append(f"{plugin_name}: not in the catalog")
            continue
        if plugin["kind"] not in ("git", "docker"):
            lines.append(f"{plugin_name}: {plugin['kind']} command, nothing to pull")
            continue
        async with _plugin_sync_locks.setdefault(plugin_name, asyncio.Lock()):
            before, after, error = await _update_plugin(plugin_name, plugin)
        if error:
            lines.append(f"{plugin_name}: pull failed — {error}")
            continue
        if before == after:
            lines.append(f"{plugin_name}: up to date ({after or '?'})")
            continue
        users = sorted(n for n, e in active.items() if e.get("plugin") == plugin_name and (only is None or n in only))
        restarted = [n for n in users if await restart_project(n)]
        if restarted:
            _log(f"pull: {plugin_name} {before} -> {after}, restarted {', '.join(restarted)}")
        lines.append(f"{plugin_name}: {before or 'new'} → {after}"
                     + (f", restarted: {', '.join(restarted)}" if restarted else ", no running projects"))
    return "\n".join(lines) or "Nothing in the catalog."


def boot() -> None:
    for name, entry in registry.list_projects(status="active").items():
        start_supervising(name)


# ---------------------------------------------------------------------------
# Deterministic command handlers — the actual side effects. Both the exact
# "controller <cmd> ..." syntax and the optional LLM tool-calling layer
# below call into these same functions; the LLM never executes anything
# itself.
# ---------------------------------------------------------------------------

def cmd_list() -> str:
    projects = registry.list_projects()
    if not projects:
        return "No projects registered."
    lines = []
    for name, e in sorted(projects.items()):
        live = "running" if name in _procs else ("supervised" if name in _supervisors else "-")
        since = e.get("status_changed_at") or e.get("created_at")
        age = f", {_age(since)}" if since else ""
        desc = f" — {e['description']}" if e.get("description") else ""
        lines.append(f"- {name}: {e['plugin']} @ {e['path']} [{e['status']}/{live}{age}]{desc}")
    return "\n".join(lines)


def cmd_paths(filter_str: str = "") -> str:
    hits = registry.search_paths(filter_str)
    if not hits:
        return f"No directories matching {filter_str!r} under {registry.roots()}"
    return "\n".join(hits)


def cmd_mkdir(name: str, root: Optional[str] = None) -> str:
    path = registry.mkdir(name, root)
    return f"Created {path}"


CLAUDE_CONFIG_FILE = Path.home() / ".claude.json"


def _trust_claude_dir(path: str) -> None:
    """Pre-accept Claude Code's interactive workspace-trust dialog for a
    project directory. Only matters for plugins that run an actual
    interactive `claude` session (kind:local, e.g. claude-remote-control) — unlike
    -p/headless mode, that dialog isn't auto-skipped there, and our
    tmux-wrapped process has nothing attached to answer an interactive
    prompt with. Harmless no-op for projects that never invoke claude.
    Best-effort: touches ~/.claude.json, which the real claude CLI also
    writes to, so a lost race just means the dialog appears once — not
    worth adding locking for."""
    if not CLAUDE_CONFIG_FILE.exists():
        return
    try:
        data = json.loads(CLAUDE_CONFIG_FILE.read_text())
        entry = data.setdefault("projects", {}).setdefault(path, {})
        entry["hasTrustDialogAccepted"] = True
        tmp = CLAUDE_CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2))
        os.replace(tmp, CLAUDE_CONFIG_FILE)
    except (json.JSONDecodeError, OSError) as exc:
        _log(f"_trust_claude_dir({path}): {exc}")


async def cmd_add(name: str, path: Optional[str] = None, plugin: str = "claude-remote-control",
                  description: str = "", api: Optional[str] = None) -> str:
    global _pending_mkdir_retry
    plugin = catalog.canonical(plugin)
    plugin_entry = catalog.get(plugin)
    if plugin_entry is None:
        return f"Unknown plugin {plugin!r}. See 'catalog list'."
    if api is not None and api.lower() != "none" and apis.get(api) is None:
        return f"No such api: {api}. See 'apis list' (or 'apis add {api} --url …')."
    project_api = _pick_project_api(plugin_entry, api)
    # Project name becomes the chat trigger AND the channel label
    # ("Cursor: <name>"). Naming a project after a catalog plugin
    # (case-insensitive — "Cursor" vs "cursor") collides with the plugin
    # identifier and is almost always the LLM mistaking "starte plugin
    # Cursor … mit Label X" for name=Cursor instead of name=X,
    # plugin=cursor. Found live: exactly that, registering "Cursor" and
    # ignoring the user's Label. Reject so the caller has to pick a real
    # project name (directory basename, or the Label/Name the user gave).
    catalog_names = {n.lower() for n in catalog.list_plugins()}
    if name.lower() in catalog_names:
        hint = Path(path).expanduser().name if path else "<directory-basename>"
        return (
            f"project name {name!r} collides with a catalog plugin — that belongs "
            f"in the plugin= argument, not name=. Use a distinct project name "
            f"(chat trigger / Label), e.g. the Label the user gave, or {hint!r}."
        )
    if path is None:
        hits = registry.search_paths(name)
        if len(hits) == 1:
            path = hits[0]
        elif len(hits) > 1:
            return "Multiple matches, be specific with --path:\n" + "\n".join(hits)
        else:
            # Armed here (plain `add <name>`, zero search hits) rather than
            # in the explicit-but-wrong-path branch below — a bare name has
            # one unambiguous default location (workspace root top level,
            # see registry.mkdir), while an explicit wrong path gives no
            # safe way to guess which org subdirectory was actually meant.
            _pending_mkdir_retry = {"name": name, "plugin": plugin, "api": api, "description": description}
            return f"No directory found for {name!r}. Use 'mkdir {name}' to create one first, or pass --path."
    elif not Path(path).expanduser().is_absolute() or not Path(path).expanduser().is_dir():
        # A bare name mistaken for an explicit path (e.g. the LLM tool-call
        # reading "in dem verzeichnis X" as "path=X" instead of "name=X" to
        # search for) would otherwise register a project whose cwd doesn't
        # exist — it can never spawn, so it crash-loops on FileNotFoundError
        # forever with nothing surfaced beyond the log. Found live: exactly
        # this, for 'aiaccountant-export'. Fall back to the same search
        # add(path=None) does, so a plain name still resolves; only error
        # out if that search also can't find it.
        #
        # The is_absolute() check matters just as much as is_dir(): a
        # relative path can coincidentally exist under *this process's*
        # cwd (e.g. a directory 'mkdir' just created, since that bug also
        # resolved relative to cwd) and pass is_dir() here, while every
        # downstream consumer resolves the same relative path against a
        # *different* cwd (kind:local's tmux server, frozen at whatever
        # its first pane's cwd was) — so it looks registered and healthy
        # here and only fails later, silently, at spawn time. Treating any
        # non-absolute path as "not a real path" and falling to search
        # closes that gap; registry.add() also now rejects relative paths
        # outright as a second layer.
        hits = registry.search_paths(path)
        if len(hits) == 1:
            path = hits[0]
        elif len(hits) > 1:
            return f"{path!r} is not a directory. Multiple name matches, be specific with --path:\n" + "\n".join(hits)
        else:
            return (
                f"{path!r} is not a directory (checked as given, and searched by that "
                f"name under {registry.roots()}). Use 'mkdir {name}' to create one first, "
                f"or pass a valid --path."
            )
    try:
        await ensure_fetched(plugin, plugin_entry)
    except Exception as exc:
        return f"Fetch failed: {exc}"
    _trust_claude_dir(path)
    entry = registry.add(name, path, plugin, description, project_api)
    start_supervising(name)
    api_note = f", api={entry['api']}" if entry.get("api") else ""
    return f"Added {name}: {entry['plugin']} @ {entry['path']}{api_note}, starting."


# ---------------------------------------------------------------------------
# Deterministic "missing directory" confirmation harness. cmd_add's "No
# directory found" reply asks the human to 'mkdir <name>' first — chaining
# that into a retry across two separate incoming chat messages needs *some*
# state, but the optional LLM tool-calling layer (run_llm_turn) may be
# running a cheap/weak model with no guarantee it re-issues add_project
# after mkdir, or may not be configured at all. This fast-path never calls
# the LLM, so a plain "ja"/"leg an" works identically either way, and takes
# priority over both dispatch_command and run_llm_turn for the one thing it
# recognizes. See cmd_add for why only the zero-search-hits case arms it.
# ---------------------------------------------------------------------------

_pending_mkdir_retry: Optional[dict] = None

_CONFIRM_WORDS = {
    "ja", "ja bitte", "yes", "y", "ok", "okay", "mach", "mach's", "mach das",
    "leg an", "leg's an", "leg es an", "anlegen", "erstellen", "erstelle",
    "create", "create it", "bitte", "los", "go",
}
_DECLINE_WORDS = {
    "nein", "no", "n", "nicht", "abbrechen", "cancel", "stop", "lass es",
}


async def _check_pending_mkdir_retry(text: str) -> Optional[str]:
    """Single-shot: the message right after a 'No directory found' reply
    either confirms, declines, or isn't about it at all — either way the
    pending state is gone after this one check, so a stray 'ja' several
    messages later (about something unrelated) can never misfire."""
    global _pending_mkdir_retry
    pending = _pending_mkdir_retry
    if pending is None:
        return None
    _pending_mkdir_retry = None
    normalized = text.strip().lower().rstrip(".!")
    if normalized in _DECLINE_WORDS:
        return "Abgebrochen."
    if normalized not in _CONFIRM_WORDS:
        return None
    try:
        path = registry.mkdir(pending["name"])
    except FileExistsError as exc:
        return str(exc)
    return await cmd_add(
        pending["name"], path, pending["plugin"],
        pending.get("description", ""), pending.get("api"),
    )


def _core_http_base() -> str:
    """SIJBA_URL is a wss://... URL (for the plugin WebSocket) — Core's
    plain HTTP admin API lives at the same host over https://."""
    return SIJBA_URL.replace("wss://", "https://").replace("ws://", "http://")


def cmd_allow_inject(name: str, allowed: bool) -> str:
    """Set whether `name`'s channel may use the cross-channel `inject`
    message (see sijba's core/channel_permissions.py). This is exact-
    syntax-only, never an LLM tool call — same reasoning as apis add/
    set-key/remove: it's a security-relevant permission change, not
    something free text should trigger on an ambiguous phrasing."""
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    channel_id = f"{entry['plugin']}:{name}"
    url = f"{_core_http_base()}/api/admin/channel-permissions/{channel_id}"
    req = urllib.request.Request(
        url, method="PATCH",
        data=json.dumps({"can_inject": allowed}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {SIJBA_TOKEN}",
            # Cloudflare in front of <account>.sijba.eu blocks the default
            # "Python-urllib/x.y" User-Agent outright (error code 1010,
            # browser-integrity check) — found live, a real 403 with a
            # valid token. Any non-default UA clears it.
            "User-Agent": "sijba-agent-controller",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            r.read()
    except urllib.error.URLError as exc:
        return f"Core update failed ({exc}) — registry.json left unchanged"
    registry.set_can_inject(name, allowed)
    return f"{channel_id}: can_inject = {allowed}"


def _core_request(method: str, path: str, body: Optional[dict] = None) -> object:
    """One call to Core's HTTP API -> parsed JSON. Blocking: use asyncio.to_thread."""
    req = urllib.request.Request(
        f"{_core_http_base()}{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {SIJBA_TOKEN}",
            "User-Agent": "sijba-agent-controller",  # see cmd_allow_inject
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.loads(resp.read())


HANDOFF_WAIT = 180.0  # how long the new plugin may take to register its channel
HANDOFF_POLL = 2.0
_background: set[asyncio.Task] = set()  # the event loop itself only keeps weak references


async def _deliver_handoff(name: str, plugin: str, text: str) -> None:
    """Once the new plugin's channel is up, send it the handoff prompt as a normal chat message.
    (Core drops a message for a channel that is not registered yet, hence the wait.)"""
    channel_id = f"{plugin}:{name}"
    deadline = time.monotonic() + HANDOFF_WAIT
    while time.monotonic() < deadline:
        if (registry.get(name) or {}).get("plugin") != plugin:
            return  # removed or switched again in the meantime
        try:
            channels = await asyncio.to_thread(_core_request, "GET", "/api/plugin/channels")
            if any(c.get("channel_id") == channel_id for c in channels):
                await asyncio.to_thread(_core_request, "POST", "/api/message", {
                    "text": text, "target": channel_id, "chat_id": channel_id, "source": "web",
                })
                _log(f"{name}: handoff sent to {channel_id}")
                return
        except (OSError, ValueError) as exc:
            _log(f"{name}: handoff to {channel_id} failed, trying again: {exc}")
        await asyncio.sleep(HANDOFF_POLL)
    _log(f"{name}: handoff not delivered, {channel_id} did not come up within {HANDOFF_WAIT:.0f}s")


async def _stop_supervising(name: str) -> None:
    """Stop the process *and* its supervisor task, so a new one can start right away."""
    task = _supervisors.get(name)
    if task is not None and name not in _procs:
        task.cancel()  # in its backoff sleep (or still fetching): nothing to terminate
    await stop_process(name, "switched")
    if task is not None:
        _, pending = await asyncio.wait({task}, timeout=15)
        if pending:
            task.cancel()
            await asyncio.wait({task}, timeout=5)
    _supervisors.pop(name, None)
    _intentional_stop.pop(name, None)


async def cmd_switch(name: str, plugin: str, api: Optional[str] = None, context: bool = True) -> str:
    """Run an existing project with another catalog plugin. Everything that can fail (unknown plugin,
    fetch, reading the chat) happens before the old agent is stopped."""
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    old = entry["plugin"]
    new = catalog.canonical(plugin)
    if new.lower() == "claude" and catalog.get(new) is None:
        new = "claude-remote-control"
    plugin_entry = catalog.get(new)
    if plugin_entry is None:
        return f"Unknown plugin {plugin!r}. See 'catalog list'."
    if new == old:
        return f"{name} already runs on {old}."
    if entry.get("status") != "active":
        return f"{name} is {entry.get('status')}. Use `restore {shlex.quote(name)}` first, then switch."
    if api is not None and api.lower() != "none" and apis.get(api) is None:
        return f"No such api: {api}. See 'apis list'."
    if api is None and plugin_entry.get("api") and apis.get(entry.get("api") or ""):
        api = entry["api"]  # the new plugin needs an API too: keep the project's own choice
    project_api = _pick_project_api(plugin_entry, api)
    try:
        await ensure_fetched(new, plugin_entry)
    except Exception as exc:
        return f"Fetch failed: {exc}. {name} still runs on {old}."

    old_spec = handoff.session_spec(catalog.PLUGINS_DIR / old)
    new_spec = handoff.session_spec(catalog.PLUGINS_DIR / new)
    session_id = handoff.native_session(entry["path"], old_spec, new_spec) if context else None
    handoff_file = None
    if context and session_id is None:
        channel_id = f"{old}:{name}"
        query = urllib.parse.urlencode({"chat_id": channel_id, "channel": channel_id, "limit": 200})
        try:
            data = await asyncio.to_thread(_core_request, "GET", f"/api/transcript?{query}")
            text = handoff.render(name, old, new, data["messages"])
            if text:
                handoff_file = handoff.write_file(entry["path"], name, text)
        except (OSError, ValueError, KeyError) as exc:
            return (f"Could not save the chat so far ({exc}). {name} still runs on {old}. "
                    f"`switch {shlex.quote(name)} {new} --no-context` switches without it.")

    notes = []
    if entry.get("can_inject"):
        # The permission belongs to the channel id, which changes. Never granted to another agent silently.
        result = await asyncio.to_thread(cmd_allow_inject, name, False)
        _log(f"{name}: switch revokes inject: {result}")
        notes.append(f"The inject permission does not move along. If the new agent should have it: "
                     f"`allow-inject {shlex.quote(name)} true`.")
    await _stop_supervising(name)
    if session_id:
        try:
            handoff.set_native_session(entry["path"], new_spec, session_id)
        except OSError as exc:
            session_id = None
            notes.append(f"Could not hand over the session ({exc}).")
    try:  # the old agent is stopped and the new one not started: nobody writes to either thread now
        await asyncio.to_thread(_core_request, "POST", "/api/admin/channels/rename",
                                {"from": f"{old}:{name}", "to": f"{new}:{name}"})
    except (OSError, ValueError) as exc:
        _log(f"{name}: chat history not moved to the new channel: {exc}")
        notes.append(f"The chat history stays under the old channel {old}:{name} ({exc}). "
                     "Moving it needs a newer sijba Core.")
    _trust_claude_dir(entry["path"])
    registry.set_plugin(name, new, project_api)
    start_supervising(name)
    _log(f"{name}: switched {old} -> {new} (session={bool(session_id)}, handoff={bool(handoff_file)})")

    if session_id:
        ctx = "Context: same session, continued in full."
    elif handoff_file:
        task = asyncio.create_task(_deliver_handoff(name, new, handoff.prompt(handoff_file, old)))
        _background.add(task)
        task.add_done_callback(_background.discard)
        ctx = (f"Context: the chat so far is in {handoff_file}; the new agent is asked to read it and "
               "answers with a short summary. Tool calls and file contents are not carried over.")
    else:
        ctx = "Context: none handed over."
    return "\n".join([f"{name}: {old} → {new}, starting. New channel: {new}:{name}", ctx, *notes])


def _format_api_name(api_name: Optional[str]) -> str:
    """Human-readable API binding (no secrets)."""
    if not api_name:
        return "(none — no AI_API_URL/KEY injected)"
    api_entry = apis.get(api_name)
    if api_entry is None:
        return f"{api_name} (unknown — see 'apis list')"
    key_state = "key set" if api_entry.get("key") else "no key"
    return f"{api_name} → {api_entry.get('url')} [{key_state}]"


def cmd_status(name: str) -> str:
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    live = "running" if name in _procs else ("supervised (starting/backoff)" if name in _supervisors else "stopped")
    created = f" (created {_age(entry['created_at'])})" if entry.get("created_at") else ""
    changed = f" ({_age(entry['status_changed_at'])})" if entry.get("status_changed_at") else ""
    plugin_name = entry["plugin"]
    plugin = catalog.get(plugin_name)
    env = (plugin or {}).get("env") or {}
    env_line = ", ".join(f"{k}={v}" for k, v in sorted(env.items())) if env else "(none)"
    api_name = _project_api_name(entry, plugin)
    return (
        f"{name}\n  path: {entry['path']}\n  plugin: {plugin_name}\n"
        f"  status: {entry['status']}{changed}\n  live: {live}{created}\n"
        f"  api: {_format_api_name(api_name)}\n"
        f"  plugin env: {env_line}\n"
        f"  description: {entry.get('description') or '(none — the plugin falls back to the README.md)'}\n"
        f"  (api is per project — change with `set-api {name} <api-name|none>`; "
        f"takes effect on next restart of this project)"
    )


def cmd_set_api(name: str, api: Optional[str]) -> str:
    """Point an existing project at an apis.json entry (or clear it)."""
    if registry.get(name) is None:
        return f"No such project: {name}"
    if api and apis.get(api) is None:
        return f"No such api: {api}. See 'apis list' (or 'apis add {api} --url …')."
    registry.set_api(name, api)
    if api:
        return (
            f"{name}: api set to {api} ({_format_api_name(api)}). "
            f"Restart this project to pick it up (e.g. pause+restore)."
        )
    return f"{name}: api cleared. Restart this project to pick it up."


async def cmd_archive(name: str) -> str:
    if registry.get(name) is None:
        return f"No such project: {name}"
    registry.set_status(name, "archived")
    await stop_process(name, "archived")
    return f"{name} archived."


async def cmd_pause(name: str) -> str:
    if registry.get(name) is None:
        return f"No such project: {name}"
    registry.set_status(name, "paused")
    await stop_process(name, "paused")
    return f"{name} paused."


def cmd_restore(name: str) -> str:
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    registry.set_status(name, "active")
    start_supervising(name)
    return f"{name} restored, starting."


async def cmd_remove(name: str, wipe: bool = False) -> str:
    entry = registry.get(name)
    if entry is None:
        return f"No such project: {name}"
    await stop_process(name, "removed")
    registry.remove(name)
    msg = f"{name} removed from registry."
    if wipe:
        import shutil
        shutil.rmtree(entry["path"], ignore_errors=True)
        msg += f" Directory {entry['path']} wiped."
    return msg


def cmd_log(n: int = 10) -> str:
    lines = list(_LOG_BUFFER)[-n:]
    return "\n".join(lines) or "(no logs yet)"


def cmd_catalog_list() -> str:
    plugins = catalog.list_plugins()
    if not plugins:
        return "No plugins in catalog."
    lines = []
    for name, p in sorted(plugins.items()):
        if p["kind"] == "git":
            detail = p["url"] + (f"@{p['ref']}" if p.get("ref") else "")
        elif p["kind"] == "docker":
            detail = p["image"]
        elif p["kind"] == "local":
            detail = " ".join(p["command"])
        else:
            detail = "?"
        desc = f" — {p['description']}" if p.get("description") else ""
        api_name = p.get("api")
        api_note = ""
        if api_name:
            api_entry = apis.get(api_name)
            configured = bool(api_entry and api_entry.get("key"))
            flag = "" if configured else ", no key set — see 'apis list'"
            url = (api_entry or {}).get("url") or "?"
            api_note = f" [default api: {api_name} → {url}{flag}]"
        lines.append(f"- {name} [{p['kind']}]: {detail}{desc}{api_note}")
    return "\n".join(lines)


def _parse_env_flag(s: Optional[str]) -> dict:
    """`--env "KEY=VAL,KEY2=VAL2"` -> {"KEY": "VAL", "KEY2": "VAL2"}. Comma-
    separated rather than repeatable --env flags because _parse_args (the
    exact-syntax parser above) keeps flags as a name->value dict, last one
    wins — a repeatable flag would silently drop all but the last pair."""
    if not s:
        return {}
    pairs = {}
    for part in s.split(","):
        key, sep, val = part.partition("=")
        if sep:
            pairs[key.strip()] = val.strip()
    return pairs


def cmd_catalog_add_git(
    name: str, url: str, ref: Optional[str] = None, description: str = "", api: Optional[str] = None,
    env: Optional[dict] = None,
) -> str:
    entry = catalog.add_git(name, url, ref, description, api, env)
    return f"Catalog: {name} added ({entry['kind']}: {url})"


def cmd_catalog_add_docker(
    name: str, image: str, description: str = "", api: Optional[str] = None, env: Optional[dict] = None,
) -> str:
    entry = catalog.add_docker(name, image, description, api, env)
    return f"Catalog: {name} added ({entry['kind']}: {image})"


def cmd_catalog_add_local(
    name: str, command: str, description: str = "", api: Optional[str] = None, env: Optional[dict] = None,
) -> str:
    argv = shlex.split(command)
    entry = catalog.add_local(name, argv, description, api, env)
    return f"Catalog: {name} added ({entry['kind']}: {' '.join(argv)})"


def cmd_catalog_set_env(name: str, env: dict) -> str:
    """Update just the env overrides on an existing catalog entry — the
    add_* commands above reject a name that's already registered, so
    changing e.g. pi's PI_MODEL after the fact needs a separate path rather
    than remove+re-add (which would also lose api=/description if the
    caller forgot to repeat them)."""
    entry = catalog.get(name)
    if entry is None:
        return f"No such plugin: {name}"
    catalog.remove(name)
    merged_env = {**entry.get("env", {}), **env}
    if entry["kind"] == "git":
        catalog.add_git(name, entry["url"], entry.get("ref"), entry.get("description", ""), entry.get("api"), merged_env)
    elif entry["kind"] == "docker":
        catalog.add_docker(name, entry["image"], entry.get("description", ""), entry.get("api"), merged_env)
    else:
        catalog.add_local(name, entry["command"], entry.get("description", ""), entry.get("api"), merged_env)
    return f"Catalog: {name} env updated ({merged_env})"


def cmd_catalog_set_api(name: str, api: Optional[str]) -> str:
    """Set the default api for *new* projects of this catalog plugin.
    Existing projects keep their own binding — change those with set-api."""
    if api and apis.get(api) is None:
        return f"No such api: {api}. See 'apis list' (or 'apis add {api} --url …')."
    entry = catalog.set_api(name, api)
    if entry is None:
        return f"No such plugin: {name}"
    if api:
        return (
            f"Catalog: {name} default api set to {api} ({_format_api_name(api)}). "
            f"Only affects new projects — existing ones: `set-api <project> …`."
        )
    return (
        f"Catalog: {name} default api cleared. "
        f"Only affects new projects — existing ones: `set-api <project> …`."
    )


def cmd_catalog_remove(name: str) -> str:
    if not catalog.remove(name):
        return f"No such plugin: {name}"
    return f"Catalog: {name} removed."


def cmd_apis_list() -> str:
    entries = apis.list_apis()
    if not entries:
        return "No APIs registered."
    lines = []
    for name, a in sorted(entries.items()):
        key_state = "key set" if a.get("key") else "no key"
        desc = f" — {a['description']}" if a.get("description") else ""
        lines.append(f"- {name}: {a['url']} [{key_state}]{desc}")
    return "\n".join(lines)


def cmd_apis_add(name: str, url: str, key: str = "", description: str = "") -> str:
    entry = apis.add(name, url, key, description)
    key_state = "key set" if entry.get("key") else "no key"
    return f"API: {name} added ({entry['url']}, {key_state})"


def cmd_apis_set_key(name: str, key: str) -> str:
    apis.set_key(name, key)
    return f"API: {name} key updated."


def cmd_apis_remove(name: str) -> str:
    if not apis.remove(name):
        return f"No such api: {name}"
    return f"API: {name} removed."


# ---------------------------------------------------------------------------
# "controller <cmd> ..." exact-syntax dispatcher
# ---------------------------------------------------------------------------

def _parse_args(rest: str) -> tuple[list[str], dict[str, str]]:
    tokens = shlex.split(rest)
    positional, flags = [], {}
    i = 0
    while i < len(tokens):
        t = tokens[i]
        if t.startswith("--"):
            key = t[2:]
            if i + 1 < len(tokens) and not tokens[i + 1].startswith("--"):
                flags[key] = tokens[i + 1]
                i += 2
            else:
                flags[key] = "true"
                i += 1
        else:
            positional.append(t)
            i += 1
    return positional, flags


HELP = (
    "Commands: list | add <name> [--path P] [--plugin cursor|claude-remote-control|...] [--api A] [--desc D] | "
    "mkdir <name> [--root R] | paths [filter] | status|show|detail <name> | "
    "set-api <name> <api|none> | "
    "switch <name> <plugin> [--api A] [--no-context] (change the agent, e.g. cursor to claude) | "
    "archive <name> | pause <name> | restore <name> | remove <name> [--wipe] | log [n] | "
    "allow-inject <name> true|false | "
    "catalog list | catalog add <name> --git URL [--ref R] [--api A] [--env K=V,K2=V2] [--desc D] | "
    "catalog add <name> --docker IMAGE [--api A] [--env K=V] [--desc D] | "
    "catalog add <name> --local \"cmd {name} {work_dir}\" [--api A] [--env K=V] [--desc D] | "
    "catalog set-env <name> --env K=V,K2=V2 | catalog set-api <name> <api|none> (default for new projects) | "
    "catalog remove <name> | "
    "apis list | apis add <name> --url URL [--key K] [--desc D] | "
    "apis set-key <name> <key> | apis remove <name> | "
    "pull [plugin|project] (update plugin code, restart what changed) | "
    "update [--check] (update the controller itself from git and restart it) | "
    "describe <name> [text] (what the project is about — the channel hint the router uses)"
)


async def dispatch_command(text: str) -> Optional[str]:
    """Try to handle `text` as an exact 'controller <cmd> ...' command.
    Returns the reply, or None if it doesn't match any known command (so the
    caller can fall back to the LLM layer, or just say "unrecognized")."""
    cmd, _, rest = text.strip().partition(" ")
    cmd = cmd.lower()
    try:
        if cmd == "list":
            return cmd_list()
        if cmd == "paths":
            return cmd_paths(rest.strip())
        if cmd == "log":
            n = int(rest.strip()) if rest.strip().isdigit() else 10
            return cmd_log(n)
        if cmd == "mkdir":
            pos, flags = _parse_args(rest)
            if not pos:
                return "usage: mkdir <name> [--root R]"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return cmd_mkdir(pos[0], flags.get("root"))
        if cmd == "add":
            pos, flags = _parse_args(rest)
            if not pos:
                return "usage: add <name> [--path P] [--plugin cursor|claude-remote-control|...] [--api A]"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return await cmd_add(pos[0], flags.get("path"), flags.get("plugin", "claude-remote-control"),
                                 flags.get("desc", ""), flags.get("api"))
        if cmd == "set-api":
            pos, _ = _parse_args(rest)
            if len(pos) < 2:
                return "usage: set-api <name> <api-name|none>"
            if len(pos) > 2:
                return None
            api_arg = pos[1]
            return cmd_set_api(pos[0], None if api_arg.lower() == "none" else api_arg)
        if cmd == "switch":
            pos, flags = _parse_args(rest)
            if len(pos) < 2:
                return "usage: switch <name> <plugin> [--api A] [--no-context]"
            if len(pos) > 2:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return await cmd_switch(pos[0], pos[1], flags.get("api"), "no-context" not in flags)
        if cmd == "catalog":
            sub, _, subrest = rest.strip().partition(" ")
            pos, flags = _parse_args(subrest)
            if sub == "list":
                return cmd_catalog_list()
            if sub == "add":
                if not pos:
                    return "usage: catalog add <name> --git URL [--ref R] [--api A] [--env K=V,K2=V2] | catalog add <name> --docker IMAGE [--api A]"
                api = flags.get("api")
                env = _parse_env_flag(flags.get("env"))
                if "git" in flags:
                    return cmd_catalog_add_git(pos[0], flags["git"], flags.get("ref"), flags.get("desc", ""), api, env)
                if "docker" in flags:
                    return cmd_catalog_add_docker(pos[0], flags["docker"], flags.get("desc", ""), api, env)
                if "local" in flags:
                    return cmd_catalog_add_local(pos[0], flags["local"], flags.get("desc", ""), api, env)
                return "usage: catalog add <name> --git URL | --docker IMAGE | --local \"cmd\" [--api A] [--env K=V,K2=V2]"
            if sub == "set-env":
                if not pos or "env" not in flags:
                    return "usage: catalog set-env <name> --env K=V,K2=V2"
                return cmd_catalog_set_env(pos[0], _parse_env_flag(flags["env"]))
            if sub == "set-api":
                if len(pos) < 2:
                    return "usage: catalog set-api <name> <api-name|none>"
                api_arg = pos[1]
                return cmd_catalog_set_api(pos[0], None if api_arg.lower() == "none" else api_arg)
            if sub == "remove":
                if not pos:
                    return "usage: catalog remove <name>"
                return cmd_catalog_remove(pos[0])
            return (
                "usage: catalog list | catalog add <name> --git URL|--docker IMAGE [--api A] [--env K=V] | "
                "catalog set-env <name> --env K=V | catalog set-api <name> <api|none> | catalog remove <name>"
            )
        if cmd == "apis":
            sub, _, subrest = rest.strip().partition(" ")
            pos, flags = _parse_args(subrest)
            if sub == "list":
                return cmd_apis_list()
            if sub == "add":
                if not pos or "url" not in flags:
                    return "usage: apis add <name> --url URL [--key K] [--desc D]"
                return cmd_apis_add(pos[0], flags["url"], flags.get("key", ""), flags.get("desc", ""))
            if sub == "set-key":
                if len(pos) < 2:
                    return "usage: apis set-key <name> <key>"
                return cmd_apis_set_key(pos[0], pos[1])
            if sub == "remove":
                if not pos:
                    return "usage: apis remove <name>"
                return cmd_apis_remove(pos[0])
            return "usage: apis list | apis add <name> --url URL [--key K] | apis set-key <name> <key> | apis remove <name>"
        if cmd in ("status", "show", "detail"):
            pos, _ = _parse_args(rest)
            if not pos:
                return f"usage: {cmd} <name>"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return cmd_status(pos[0])
        if cmd == "archive":
            pos, _ = _parse_args(rest)
            if not pos:
                return "usage: archive <name>"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return await cmd_archive(pos[0])
        if cmd == "pause":
            pos, _ = _parse_args(rest)
            if not pos:
                return "usage: pause <name>"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return await cmd_pause(pos[0])
        if cmd == "allow-inject":
            pos, _ = _parse_args(rest)
            if len(pos) != 2 or pos[1] not in ("true", "false"):
                return "usage: allow-inject <name> true|false"
            return cmd_allow_inject(pos[0], pos[1] == "true")
        if cmd in ("restore", "resume"):
            pos, _ = _parse_args(rest)
            if not pos:
                return f"usage: {cmd} <name>"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return cmd_restore(pos[0])
        if cmd == "remove":
            pos, flags = _parse_args(rest)
            if not pos:
                return "usage: remove <name> [--wipe]"
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command (names with spaces must be quoted)
            return await cmd_remove(pos[0], flags.get("wipe") == "true")
        if cmd == "describe":
            r = rest.strip()
            if not r:
                return "usage: describe <name> [text]  (text '-' clears it)"
            if r[0] in "\"'":          # quoted name with spaces
                end = r.find(r[0], 1)
                name, text = (r[1:end], r[end + 1:].strip()) if end > 0 else (r[1:], "")
            else:
                name, _, text = r.partition(" ")
            return await cmd_describe(name, text.strip() or None)
        if cmd in ("update", "self-update"):
            pos, flags = _parse_args(rest)
            if pos:
                return None  # extra words = free text, not an exact command
            return await cmd_self_update(check_only="check" in flags)
        if cmd == "pull":
            pos, _ = _parse_args(rest)
            if len(pos) > 1:
                return None  # extra words = free text, not an exact command
            return await cmd_pull(pos[0] if pos else None)
        if cmd in ("help", ""):
            return HELP
    except Exception as exc:
        return f"Error: {exc}"
    return None


# ---------------------------------------------------------------------------
# Optional LLM tool-calling layer — only used for free text that doesn't
# match an exact command above. Same OpenRouter-style config as
# plugins-builtin/router/main.py. The LLM only ever selects/parameterizes
# one of the cmd_* functions above via tool_calls; it never has a side
# effect of its own.
# ---------------------------------------------------------------------------

TOOLS = [
    {"type": "function", "function": {
        "name": "list_projects", "description": "List all registered projects with status.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "list_paths", "description": "Search directories under the configured workspace roots.",
        "parameters": {"type": "object", "properties": {
            "filter": {"type": "string", "description": "substring to match against directory names"}
        }},
    }},
    {"type": "function", "function": {
        "name": "mkdir", "description": "Create a brand-new project directory. Does not register it.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "root": {"type": "string", "description": "Existing org-level subdirectory under the "
                     "workspace root, e.g. 'edvbartl' — NOT a full path. Check 'paths' or 'list' "
                     "first for the org name already in use; do not invent a new spelling."}
        }, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "add_project",
        "description": "Register a project and start its session, using a plugin from the catalog "
                        "(see list_catalog). Omit path to auto-search by name. "
                        "name is the chat trigger / channel Label — NEVER a catalog plugin "
                        "name like 'cursor' or 'claude-remote-control' (those go in plugin=). "
                        "Optional api= picks which apis.json entry this project uses "
                        "(default: catalog plugin default, else sole/first registered API).",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "project name = chat trigger / Label "
                "(e.g. 'sijba-root'). Not the plugin. Must not equal a catalog plugin name."},
            "path": {"type": "string"},
            "plugin": {"type": "string", "description": "catalog plugin name, e.g. 'claude-remote-control', 'cursor', or a custom one"},
            "description": {"type": "string", "description": "one sentence on what the project is about — "
                "becomes the channel hint the router uses to pick this channel"},
            "api": {"type": "string", "description": "apis.json entry name for this project "
                "(AI_API_URL/KEY). Omit to use the catalog default / sole-or-first API."},
        }, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "status", "description": "Show details for one project (incl. which API it uses).",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "set_project_api",
        "description": "Point an existing project at an apis.json entry (or 'none' to clear). "
                        "Per-project — two channels on the same plugin can use different APIs. "
                        "Takes effect after the project is restarted.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"},
            "api": {"type": "string", "description": "apis.json name, or 'none' to clear"},
        }, "required": ["name", "api"]},
    }},
    {"type": "function", "function": {
        "name": "switch_project",
        "description": "Change which agent (catalog plugin) runs an existing project, e.g. from cursor to "
                        "claude-remote-control. Keeps folder, name and description and hands the chat over. "
                        "Use this instead of remove_project + add_project.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string", "description": "existing project name"},
            "plugin": {"type": "string", "description": "catalog plugin to switch to"},
            "api": {"type": "string", "description": "apis.json entry; omit for the default"},
            "keep_context": {"type": "boolean", "description": "default true; false only if the user "
                "explicitly wants to start without the previous conversation"},
        }, "required": ["name", "plugin"]},
    }},
    {"type": "function", "function": {
        "name": "archive_project", "description": "Stop a project's session, no auto-restart.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "restore_project", "description": "Reactivate an archived/paused project.",
        "parameters": {"type": "object", "properties": {"name": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "describe_project", "description": "Show (no description given) or set what a project is "
            "about. It becomes the project's channel hint, which the sijba router uses to pick the channel.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "description": {"type": "string"}}, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "pull_updates", "description": "Update plugin code (git pull / docker pull) and restart "
            "the running projects whose plugin changed. No target = every catalog plugin; target = one "
            "catalog plugin name or one project name.",
        "parameters": {"type": "object", "properties": {"target": {"type": "string"}}},
    }},
    {"type": "function", "function": {
        "name": "remove_project", "description": "Unregister a project. wipe=true also deletes its directory.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "wipe": {"type": "boolean"}
        }, "required": ["name"]},
    }},
    {"type": "function", "function": {
        "name": "list_catalog", "description": "List available plugins (cursor, claude-remote-control, and any custom git/docker ones), "
                        "each noting whether it needs an API (see list_apis) and whether that API has a key configured.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "list_apis",
        "description": "List registered AI APIs (name, URL, whether a key is configured) that a project can "
                        "reference via api=/set_project_api. Never returns the actual key.",
        "parameters": {"type": "object", "properties": {}},
    }},
    {"type": "function", "function": {
        "name": "add_git_plugin",
        "description": "Register a new plugin sourced from a git repo. The repo must contain main.py "
                        "at its root implementing the plugin contract (see sijba-claude-headless-plugin for an example).",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "url": {"type": "string"},
            "ref": {"type": "string"}, "description": {"type": "string"},
            "api": {"type": "string", "description": "default apis.json entry for *new* projects of "
                    "this plugin (AI_API_URL/KEY). Must already exist — this never creates an api entry. "
                    "Live binding is per project (set_project_api)."},
        }, "required": ["name", "url"]},
    }},
    {"type": "function", "function": {
        "name": "add_docker_plugin", "description": "Register a new plugin sourced from a docker image.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "image": {"type": "string"}, "description": {"type": "string"},
            "api": {"type": "string", "description": "see add_git_plugin's api param"},
        }, "required": ["name", "image"]},
    }},
    {"type": "function", "function": {
        "name": "add_local_plugin",
        "description": "Register a new plugin that's just a locally-installed command, no fetch step "
                        "(e.g. `claude --remote-control {name}`). Runs in the project's own directory. "
                        "{name} and {work_dir} placeholders are substituted at start time.",
        "parameters": {"type": "object", "properties": {
            "name": {"type": "string"}, "command": {"type": "string"}, "description": {"type": "string"},
            "api": {"type": "string", "description": "see add_git_plugin's api param"},
        }, "required": ["name", "command"]},
    }},
    # No remove_plugin here on purpose — see cmd_catalog_remove. Deleting a
    # catalog entry is shared, high-blast-radius state (breaks every future
    # add_project for that plugin, for every project, not just one), unlike
    # remove_project which only ever touches one project's own registry
    # entry. Found live: asked to clean up a badly-named *project* called
    # "cursor", the model called remove_plugin("cursor") instead of
    # remove_project("cursor") — deleting the whole cursor catalog entry
    # and silently breaking every subsequent cursor-agent request until a
    # human noticed something was off and it got manually restored. Catalog
    # removal now requires the exact "controller catalog remove <name>"
    # command, typed by a human on purpose.
    #
    # Same reasoning for apis add/set-key/remove: those write secrets
    # (apis.json), so they're exact-syntax-only ("controller apis ..."),
    # never LLM tool calls. list_apis is read-only and never returns the
    # key itself, so it's safe to expose.
]

_TOOL_IMPL = {
    "list_projects": lambda **kw: cmd_list(),
    "list_paths": lambda **kw: cmd_paths(kw.get("filter", "")),
    "mkdir": lambda **kw: cmd_mkdir(kw["name"], kw.get("root")),
    "add_project": lambda **kw: cmd_add(kw["name"], kw.get("path"), kw.get("plugin", "claude-remote-control"),
                                        kw.get("description", ""), kw.get("api")),
    "describe_project": lambda **kw: cmd_describe(kw["name"], kw.get("description")),
    "status": lambda **kw: cmd_status(kw["name"]),
    "set_project_api": lambda **kw: cmd_set_api(
        kw["name"], None if str(kw.get("api", "")).lower() == "none" else kw.get("api")),
    "switch_project": lambda **kw: cmd_switch(
        kw["name"], kw["plugin"], kw.get("api"), kw.get("keep_context", True)),
    "archive_project": lambda **kw: cmd_archive(kw["name"]),
    "restore_project": lambda **kw: cmd_restore(kw["name"]),
    "pull_updates": lambda **kw: cmd_pull(kw.get("target")),
    "remove_project": lambda **kw: cmd_remove(kw["name"], kw.get("wipe", False)),
    "list_catalog": lambda **kw: cmd_catalog_list(),
    "list_apis": lambda **kw: cmd_apis_list(),
    "add_git_plugin": lambda **kw: cmd_catalog_add_git(
        kw["name"], kw["url"], kw.get("ref"), kw.get("description", ""), kw.get("api")),
    "add_docker_plugin": lambda **kw: cmd_catalog_add_docker(
        kw["name"], kw["image"], kw.get("description", ""), kw.get("api")),
    "add_local_plugin": lambda **kw: cmd_catalog_add_local(
        kw["name"], kw["command"], kw.get("description", ""), kw.get("api")),
}

SYSTEM_PROMPT = (
    "You are the sijba agent controller. You manage coding-agent sessions, one per "
    "project directory, each backed by a plugin from the catalog. ALWAYS call "
    "list_catalog first, before add_project — match the user's wording against the "
    "catalog entries' names/descriptions precisely. If the chosen plugin's listing "
    "says '[needs api: X, no key set]', add_project will still start it, but say so up "
    "front — the session will fail until a human runs 'controller apis set-key X ...'; "
    "never try to set the key yourself, you have no tool for that. API binding is per "
    "project (add_project api= / set_project_api), not shared across all uses of a plugin. "
    "A bare request for 'Claude' / "
    "'Claude Code' / 'a Claude session' / 'remote control' / 'pair with my phone' "
    "means the 'claude-remote-control' plugin (an interactive Claude Code session). Use "
    "'cursor' only when they explicitly say Cursor. "
    "If the user already gave an explicit path (starts with / or ~, or otherwise "
    "clearly names a directory), use it AS-IS for add_project's path argument — do "
    "not call list_paths to double-check it first, and never discard a path you "
    "were explicitly given just because list_paths doesn't find it. list_paths only "
    "searches the configured workspace roots, which is a small subset of the "
    "filesystem — a miss there says nothing about whether an explicitly-given path "
    "is real. "
    "Only call list_paths when the path is genuinely unknown (the user gave just a "
    "name, not a path). A miss there does NOT mean the project doesn't exist either "
    "— it only means it's not under the configured workspace roots. Only call mkdir "
    "when the user is clearly asking to create something new (e.g. 'set up a new "
    "project for X'); if they're referring to an existing project by name and "
    "list_paths missed, say you couldn't find it under the configured roots and ask "
    "for the path instead of silently creating an empty directory. "
    "Project name vs plugin — keep these strictly apart. Phrases like 'plugin "
    "Cursor', 'starte Cursor', 'mit remote-control' / 'mit claude-remote-control' name the catalog plugin (plugin= "
    "argument). Phrases like 'Label X', 'Name X', 'Bezeichnung X', 'als X', "
    "'mit Label/Name X' name the project (name= argument = chat trigger / "
    "channel label). Example: 'starte plugin Cursor in /home/x/sijba mit "
    "Label/Name sijba-root' -> add_project(name='sijba-root', "
    "path='/home/x/sijba', plugin='cursor'). Likewise 'add claude-channel plugin in "
    "new directory edvbartl/tmux-recherche with name tmux-recherche' -> "
    "mkdir(name='tmux-recherche', root='edvbartl'), then add_project("
    "name='tmux-recherche', path=<path mkdir returned>, plugin='claude-channel'). "
    "Keep the project name exactly as "
    "the user gave it — never split a multi-word name across the search filter "
    "and the registered project name. If they don't give a name/Label at all, "
    "derive one from the target directory's own name (e.g. '/home/x/Obsidian' "
    "-> 'obsidian') — NEVER use the plugin's name as the project name "
    "(case-insensitive: not 'cursor', 'Cursor', 'remote-control', 'claude-remote-control', ...), that collides "
    "with the plugin identifier and makes the project ambiguous later. "
    "A project (registry) and a plugin (catalog) are different things, even when "
    "they share a name — e.g. project 'cursor' vs the catalog's 'cursor' plugin. "
    "*_project tools only ever affect that one project. If a project happens to be "
    "named the same as a plugin, that is never a reason to touch the catalog — you "
    "have no catalog-removal tool at all, on purpose. "
    "Changing the agent of an existing project ('wechsle X von cursor auf claude', 'switch X to "
    "cursor') means switch_project, never remove_project + add_project. "
    "Stopping/removing a project: 'entfernen', 'löschen', 'raus damit', 'delete', "
    "'remove', 'unregister', 'kill' all mean call remove_project(name=...) — match "
    "the name case-insensitively against the project list (call list_projects first "
    "if you're not sure of the exact stored casing, e.g. user says 'teslabox' but "
    "it's registered as 'TeslaBox'). 'stop but keep it registered for later' means "
    "archive_project; 'bring it back' means restore_project. You MUST actually call "
    "the matching tool and see its result before telling the user it's done — never "
    "say something was removed/archived/restored/added/created unless that came back "
    "as a tool result in THIS turn. If no tool matches the request, say so instead "
    "of guessing. "
    "Keep replies short."
)


def _post(url: str, payload: dict, extra_headers: dict = None) -> dict:
    data = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if LLM_API_KEY:
        headers["Authorization"] = f"Bearer {LLM_API_KEY}"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


# Conversation memory for the LLM layer, across separate incoming chat
# messages (not just within one turn's tool-calling rounds). Without this,
# a clarifying follow-up ("edvbartl/zahnrad" after being asked for a path)
# arrives with zero context connecting it to what was actually being asked
# — the model has no way to know it's an answer to its own question.
# Global, not per-channel: there's only ever one "controller" channel today.
# Holds plain user/assistant turns only (not the tool-call scaffolding a
# single turn generates internally) to stay compact.
_llm_history: list[dict] = []
LLM_HISTORY_TURNS = 20  # ~10 back-and-forths
# These are meant to be short, self-contained exchanges ("which directory did
# you mean?" / "edvbartl/zahnrad"), not day-spanning conversations — carrying
# stale context past a long idle gap risks the model conflating an unrelated
# new request with whatever was being discussed hours ago. Reset on the next
# turn's arrival rather than on a timer, so an idle controller doesn't need
# its own background task just to expire history nobody's using anyway.
LLM_HISTORY_TTL = 900  # seconds
_llm_history_last_at = 0.0


def _tool_call_line(fn_name: str, fn_args: dict, result: str) -> str:
    """One line for the chat: what the LLM called and the first line of what came back."""
    def short(value: object, limit: int) -> str:
        text = " ".join(str(value).split()).replace("`", "'")
        return text if len(text) <= limit else text[:limit - 1] + "…"

    args = ", ".join(f"{k}={short(v, 120)}" for k, v in fn_args.items())
    lines = result.strip().splitlines() or ["(empty)"]
    more = f" (+{len(lines) - 1} lines)" if len(lines) > 1 else ""
    return f"- `{fn_name}({args})` → {short(lines[0], 160)}{more}"


async def run_llm_turn(user_text: str) -> str:
    global _llm_history_last_at
    if not LLM_API_KEY:
        return f"Unrecognized command. {HELP}"

    now = time.time()
    if now - _llm_history_last_at > LLM_HISTORY_TTL:
        _llm_history.clear()
    _llm_history_last_at = now

    _llm_history.append({"role": "user", "content": user_text})
    messages = [{"role": "system", "content": SYSTEM_PROMPT}] + _llm_history[-LLM_HISTORY_TURNS:]

    final_reply = "Gave up after 5 tool-call rounds."
    calls: list[str] = []  # shown below the reply, whatever the model itself claims to have done
    loop = asyncio.get_event_loop()
    for _ in range(5):
        try:
            resp = await loop.run_in_executor(
                None,
                lambda: _post(f"{LLM_API_URL}/chat/completions",
                               {"model": LLM_MODEL, "messages": messages, "tools": TOOLS, "temperature": 0.2}),
            )
        except urllib.error.HTTPError as exc:
            final_reply = f"LLM error: HTTP {exc.code}"
            break
        except Exception as exc:
            final_reply = f"LLM error: {exc}"
            break

        msg = resp["choices"][0]["message"]
        tool_calls = msg.get("tool_calls") or []
        if not tool_calls:
            final_reply = msg.get("content") or "(no reply)"
            break

        messages.append(msg)
        for tc in tool_calls:
            fn_name = tc["function"]["name"]
            try:
                fn_args = json.loads(tc["function"].get("arguments") or "{}")
            except json.JSONDecodeError:
                fn_args = {}
            impl = _TOOL_IMPL.get(fn_name)
            if impl is None:
                result = f"unknown tool {fn_name}"
            else:
                try:
                    out = impl(**fn_args)
                    result = await out if asyncio.iscoroutine(out) else out
                except Exception as exc:
                    result = f"error: {exc}"
            _log(f"llm tool_call {fn_name}({fn_args}) -> {str(result)[:200]!r}")
            calls.append(_tool_call_line(fn_name, fn_args, str(result)))
            messages.append({"role": "tool", "tool_call_id": tc["id"], "content": str(result)})

    _llm_history.append({"role": "assistant", "content": final_reply})
    del _llm_history[:-LLM_HISTORY_TURNS]
    # Not part of the history: the model would start to write such a list itself instead of calling tools.
    return final_reply + ("\n\n**Tool calls:**\n" + "\n".join(calls) if calls else "")


# ---------------------------------------------------------------------------
# sijba plugin protocol (control channel)
# ---------------------------------------------------------------------------

class ControllerClient:
    def __init__(self):
        self.ws = None
        self.shutdown_event = asyncio.Event()
        self._reconnect_backoff = 5
        self._msg_queue: asyncio.Queue = asyncio.Queue()
        self._worker_task: asyncio.Task | None = None
        self._inflight: dict[str, asyncio.Event] = {}
        self._completed_replies: dict[str, str] = {}

    async def connect(self):
        ws_url = SIJBA_URL.replace("https://", "wss://").replace("http://", "ws://")
        ws_url = f"{ws_url}/api/plugin/ws"
        _log(f"Connecting to {ws_url} as {PLUGIN_ID}")
        self.ws = await websockets.connect(
            ws_url, ping_interval=30, ping_timeout=60, close_timeout=5,
            additional_headers={"Authorization": f"Bearer {SIJBA_TOKEN}"},
        )
        _log("Connected!")

        await self.ws.send(json.dumps({
            "type": "register",
            "plugin_id": PLUGIN_ID,
            "capabilities": ["conversation", "tools"],
            "channels": {
                CHANNEL_ID: {
                    "label": "Agent Controller" if CONTROLLER_NAME == "controller"
                             else f"Agent Controller ({CONTROLLER_NAME})",
                    "hint": (
                        f"Manage per-project coding-agent sessions. Trigger: '@{CONTROLLER_NAME} ...'. " + HELP
                    ),
                    # Core only routes message text on an explicit @mention.
                    "triggers": [f"@{CONTROLLER_NAME}"],
                    "capabilities": ["admin"],
                    "metadata": {},
                }
            },
        }))
        self._reconnect_backoff = 5
        self._worker_task = asyncio.create_task(self._message_worker())
        try:
            await self.message_loop()
        finally:
            if self._worker_task is not None:
                self._worker_task.cancel()
                try:
                    await self._worker_task
                except asyncio.CancelledError:
                    pass
                self._worker_task = None

    async def _message_worker(self) -> None:
        while True:
            msg = await self._msg_queue.get()
            try:
                await self.handle_message(msg)
            except Exception as exc:
                _log(f"handle_message error: {exc}")
            finally:
                self._msg_queue.task_done()

    async def message_loop(self):
        try:
            async for raw in self.ws:
                msg = json.loads(raw)
                mtype = msg.get("type")
                if mtype == "registered":
                    _log(f"Plugin registered: {msg['plugin_id']}")
                elif mtype == "channel_registered":
                    _log(f"Channel registered: {msg['channel_id']} (ok={msg.get('ok')})")
                elif mtype == "message":
                    await self._msg_queue.put(msg)
                elif mtype == "ping":
                    await self.ws.send(json.dumps({"type": "pong"}))
                elif mtype == "error":
                    _log(f"Server error: {msg.get('message')}")
        except websockets.ConnectionClosed:
            _log("Connection closed")
        except Exception as exc:
            _log(f"Message loop error: {exc}")

    def _remember_reply(self, envelope_id: str, text: str) -> None:
        self._completed_replies[envelope_id] = text
        while len(self._completed_replies) > 50:
            oldest = next(iter(self._completed_replies))
            self._completed_replies.pop(oldest, None)

    async def _send_reply(self, channel_id: str, envelope_id: str, text: str) -> None:
        try:
            await self.ws.send(json.dumps({
                "type": "reply", "channel": channel_id, "envelope_id": envelope_id,
                "text": text, "continue": True,
            }))
        except Exception as exc:
            _log(f"Failed to send reply: {exc}")

    async def handle_message(self, msg: dict):
        channel_id = msg["channel"]
        payload = msg["payload"]
        envelope_id = payload["envelope_id"]
        text = payload["text"]

        if envelope_id in self._completed_replies:
            _log(f"redelivery of completed envelope={envelope_id} — resending reply")
            await self._send_reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return
        if envelope_id in self._inflight:
            _log(f"redelivery of in-flight envelope={envelope_id} — waiting")
            await self._inflight[envelope_id].wait()
            if envelope_id in self._completed_replies:
                await self._send_reply(channel_id, envelope_id, self._completed_replies[envelope_id])
            return

        done = asyncio.Event()
        self._inflight[envelope_id] = done
        try:
            for trigger in (CONTROLLER_NAME, f"@{CONTROLLER_NAME}"):
                if text.lower().startswith(trigger):
                    text = text[len(trigger):].strip()
                    break
            if not text:
                text = "help"

            # Full visibility into what came in and which path answered it —
            # found live (TeslaBox, then gridfinity-box): a user asks to
            # remove a project, gets told it's done, nothing actually
            # changes, and there is *zero* trace anywhere of why, because
            # only successful LLM tool calls were ever logged. Without
            # logging the raw request and which handler produced the reply,
            # every failure like that is unfalsifiable after the fact.
            _log(f"<- [{channel_id}] {text!r}")
            reply = await _check_pending_mkdir_retry(text)
            path = "mkdir_retry"
            if reply is None:
                reply = await dispatch_command(text)
                path = "exact_cmd"
            if reply is None:
                reply = await run_llm_turn(text)
                path = "llm"
            _log(f"-> [{channel_id}] via {path}: {reply[:200]!r}")

            self._remember_reply(envelope_id, reply)
            await self._send_reply(channel_id, envelope_id, reply)
        finally:
            done.set()
            self._inflight.pop(envelope_id, None)
    async def run_forever(self):
        loop = asyncio.get_event_loop()

        def _request_shutdown() -> None:
            # Just setting the event isn't enough — the loop below is
            # blocked inside message_loop()'s `async for raw in self.ws`,
            # which only unblocks on a connection event. Without closing
            # the socket here too, shutdown_event.is_set() never gets
            # re-checked until the connection drops on its own (a stale
            # sijba, a ping timeout, ...) — verified live: a plain
            # `systemctl restart` left this hung for the full 90s
            # DefaultTimeoutStopSec before systemd killed it by force,
            # which (with a delegated cgroup) took every supervised child
            # down with it instead of the controlled terminate_all_children()
            # cleanup below ever running.
            self.shutdown_event.set()
            if self.ws is not None:
                asyncio.ensure_future(self.ws.close())

        global _shutdown_hook
        _shutdown_hook = _request_shutdown
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, _request_shutdown)
            except NotImplementedError:
                pass

        while not self.shutdown_event.is_set():
            try:
                await self.connect()
            except Exception as exc:
                _log(f"Connection failed: {exc}")
            if self.shutdown_event.is_set():
                break
            _log(f"Reconnecting in {self._reconnect_backoff}s...")
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=self._reconnect_backoff)
            except asyncio.TimeoutError:
                pass
            self._reconnect_backoff = min(self._reconnect_backoff * 2, 300)

        await terminate_all_children()
        _log("Shutdown complete")


async def main() -> None:
    boot()
    client = ControllerClient()
    await client.run_forever()


if __name__ == "__main__":
    asyncio.run(main())
