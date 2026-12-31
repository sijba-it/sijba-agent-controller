"""Plugin catalog: which backends the controller knows how to run, and
where they come from — cursor and claude-remote-control are the built-in ones.

Unlike registry.json (which instances are actually running, local machine
state, gitignored), this is config: shareable across machines, meant to be
committed. `controller.py` lets you edit it from chat the same way it edits
the registry (locked read-modify-write), but the file itself is meant to be
readable/reviewable on its own.

A plugin entry may carry an optional `api` field naming an entry in
apis.py's registry (e.g. "openrouter") — that is only the *default* for
new projects created with this plugin. The live binding lives on each
project in registry.json (`set-api <project> …`); spawn injects that
project's API as AI_API_URL/KEY/NAME. Secrets stay in apis.json.
"""
from __future__ import annotations

import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Optional

CATALOG_FILE = Path(os.environ.get("CATALOG_FILE", Path(__file__).parent / "catalog.json"))

# Where git-sourced plugins get cloned to. Fetched content, not authored
# here — gitignored, same reasoning as registry.json.
PLUGINS_DIR = Path(os.environ.get("PLUGINS_DIR", Path(__file__).parent / "_plugins"))

KINDS = {"git", "docker", "local"}

_GITEA = "ssh://git@REDACTED-GIT-HOST:7999/sijba"


# Plugins that were renamed: old catalog name -> current one. Old names keep working (projects in registry.json
# still say "remote-control"); the catalog, the registry and the _plugins/ clone are migrated on first touch.
ALIASES = {"remote-control": "claude-remote-control"}


def canonical(name: str) -> str:
    return ALIASES.get(name, name)


def _migrate_catalog(data: dict) -> None:
    for old, new in ALIASES.items():
        if old in data and new not in data:
            data[new] = data.pop(old)
            src, dst = PLUGINS_DIR / old, PLUGINS_DIR / new
            if src.is_dir() and not dst.exists():
                try:
                    src.rename(dst)  # keep the clone, no re-download
                except OSError:
                    pass


def _default_data() -> dict:
    return {
        "cursor": {
            "kind": "git", "url": f"{_GITEA}/sijba-cursor-plugin.git", "ref": None,
            "description": "Cursor Agent CLI, one-shot turns via --resume",
        },
        "claude-remote-control": {
            "kind": "git",
            "url": "https://github.com/sijba-it/sijba-claude-remote-control-plugin.git",
            "ref": None,
            "env": {"CLAUDE_CMD": "claude", "REMOTE_CONTROL_CAPACITY": "1"},
            "description": (
                "Claude Code Remote Control: phone prompts and answers in the sijba "
                "channel; chat messages relay to the active RC session."
            ),
        },
    }


@contextmanager
def _locked() -> Iterator[dict]:
    CATALOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    is_new = not CATALOG_FILE.exists()
    CATALOG_FILE.touch(exist_ok=True)
    with open(CATALOG_FILE, "r+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            raw = f.read().strip()
            data = json.loads(raw) if raw else (_default_data() if is_new else {})
            _migrate_catalog(data)
            yield data
            tmp = CATALOG_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
            os.replace(tmp, CATALOG_FILE)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load() -> dict:
    with _locked() as data:
        return data


def expand_env(env: dict | None) -> dict:
    """A plugin's catalog `env` for a process on THIS machine: `~/...`, `$HOME` and `${HOME}` mean
    the home of the user the controller runs as. The catalog is committed and shared, so it must
    not name one person's home (it used to hold /home/rbartl/.local/bin/cursor-agent, which fails
    with "Permission denied" for every other user). Everything else is left as written. Not used for
    docker plugins: there `$HOME` is the container's."""
    home = os.path.expanduser("~")

    def one(value):
        if not isinstance(value, str):
            return value
        if value.startswith("~"):
            value = os.path.expanduser(value)
        return value.replace("${HOME}", home).replace("$HOME", home)

    return {key: one(val) for key, val in (env or {}).items()}


def get(name: str) -> Optional[dict]:
    return load().get(canonical(name))


def list_plugins() -> dict:
    return load()


def _add(name: str, entry: dict) -> dict:
    with _locked() as data:
        if name in data:
            raise ValueError(f"plugin {name!r} already in catalog")
        entry = {**entry, "added_at": time.time()}
        data[name] = entry
        return dict(entry)


def add_git(
    name: str, url: str, ref: Optional[str] = None, description: str = "",
    api: Optional[str] = None, env: Optional[dict] = None,
) -> dict:
    return _add(name, {
        "kind": "git", "url": url, "ref": ref, "description": description, "api": api, "env": env or {},
    })


def add_docker(
    name: str, image: str, description: str = "", api: Optional[str] = None, env: Optional[dict] = None,
) -> dict:
    return _add(name, {
        "kind": "docker", "image": image, "description": description, "api": api, "env": env or {},
    })


def add_local(
    name: str, command: list[str], description: str = "", api: Optional[str] = None,
    env: Optional[dict] = None,
) -> dict:
    """A plugin that's just a local command — no fetch step. `command` may
    use `{name}`/`{work_dir}` placeholders, filled in at spawn time."""
    return _add(name, {
        "kind": "local", "command": command, "description": description, "api": api, "env": env or {},
    })


def set_api(name: str, api: Optional[str]) -> Optional[dict]:
    """Set or clear the catalog entry's `api` reference (apis.py name). Returns
    the updated entry, or None if the plugin is not in the catalog."""
    name = canonical(name)
    with _locked() as data:
        entry = data.get(name)
        if entry is None:
            return None
        if api:
            entry["api"] = api
        else:
            entry.pop("api", None)
        data[name] = entry
        return dict(entry)


def remove(name: str) -> bool:
    with _locked() as data:
        return data.pop(name, None) is not None
