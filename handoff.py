"""Carrying a conversation over when a project changes its plugin (`switch`).

Nothing in here knows a particular plugin:

- native: a plugin may ship a `sijba-plugin.json` that says which session store it uses and where it keeps the
  id of its current session. If the old and the new plugin name the same store, the new one is given the
  session id and continues with the full context.
- file: otherwise the chat as sijba Core recorded it (user messages and replies, no tool calls or file
  contents) is written into the project folder, and the new agent is asked to read it. Works with any plugin.

    {"session": {"store": "claude-code",
                 "file": ".claude-headless.json",
                 "transcript": "~/.claude/projects/{dir}/{id}.jsonl"}}

`file` is a JSON file in the project folder whose "session_id" the plugin resumes on start. `transcript`
(optional) must exist for the session to be handed over; {dir} is the project path with every character other
than letters and digits replaced by "-".
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Optional

MANIFEST = "sijba-plugin.json"

MAX_CHARS = 60_000  # newest part of the chat that is handed over, roughly 15k tokens


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def session_spec(plugin_dir: Path) -> Optional[dict]:
    """The `session` part of a plugin's manifest, or None if it has none (or an unusable one)."""
    spec = _read_json(plugin_dir / MANIFEST).get("session")
    if not isinstance(spec, dict) or not isinstance(spec.get("store"), str):
        return None
    fname = spec.get("file")
    if not isinstance(fname, str) or fname in ("", ".", "..") or Path(fname).name != fname:
        return None  # only a file directly in the project folder
    return spec


def native_session(work_dir: str, old: Optional[dict], new: Optional[dict]) -> Optional[str]:
    """The session id the new plugin can simply resume (arguments: both session specs), or None if the
    context needs a handoff file."""
    if not old or not new or old["store"] != new["store"]:
        return None
    sid = _read_json(Path(work_dir) / old["file"]).get("session_id")
    if not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", sid):
        return None
    transcript = old.get("transcript")
    if isinstance(transcript, str):
        slug = re.sub(r"[^A-Za-z0-9]", "-", str(Path(work_dir).resolve()))
        path = os.path.expanduser(transcript.replace("{dir}", slug).replace("{id}", sid))
        if not os.path.exists(path):
            return None
    return sid


def set_native_session(work_dir: str, new: dict, session_id: str) -> None:
    path = Path(work_dir) / new["file"]
    path.write_text(json.dumps({**_read_json(path), "session_id": session_id}, indent=2))


def render(name: str, old: str, new: str, messages: list[dict]) -> str:
    """The chat as markdown, oldest first, cut to the newest MAX_CHARS. Empty if there is nothing to tell."""
    parts: list[str] = []
    size = 0
    cut = False
    for msg in reversed(messages):
        text = (msg.get("text") or "").strip()
        who = {"user": "User", "bot": f"Agent ({old})"}.get(msg.get("role") or "")
        if not text or who is None:
            continue
        part = f"### {who}, {msg.get('ts') or '?'}\n\n{text}\n"
        if parts and size + len(part) > MAX_CHARS:
            cut = True
            break
        parts.append(part)
        size += len(part)
    if not parts:
        return ""
    head = (
        f"# Handoff: {name}, {old} -> {new}\n\n"
        "Chat between the user and the previous agent of this project, oldest first. It is history for "
        "context, not a list of open tasks. Tool calls and file contents are not included.\n"
    )
    if cut:
        head += "Older messages were left out.\n"
    return head + "\n" + "\n".join(reversed(parts))


def file_name(name: str) -> str:
    # with the project name: two projects may share one folder
    return f".sijba-handoff-{re.sub(r'[^A-Za-z0-9._-]', '_', name)}.md"


def write_file(work_dir: str, name: str, text: str) -> str:
    """Write the handoff file (readable only by this user, hidden from git) -> its name."""
    fname = file_name(name)
    path = Path(work_dir) / fname
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
    _git_exclude(work_dir, ".sijba-handoff-*.md")
    return fname


def _git_exclude(work_dir: str, pattern: str) -> None:
    """Local ignore rule (.git/info/exclude), so that `git add -A` does not commit a private chat."""
    try:
        res = subprocess.run(["git", "-C", work_dir, "rev-parse", "--git-path", "info/exclude"],
                             capture_output=True, text=True, timeout=10)
        if res.returncode != 0:
            return  # not a git repository
        path = Path(work_dir) / res.stdout.strip()
        current = path.read_text() if path.exists() else ""
        if pattern not in current.splitlines():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(current + ("\n" if current and not current.endswith("\n") else "") + pattern + "\n")
    except (OSError, subprocess.SubprocessError):
        pass


def prompt(fname: str, old: str) -> str:
    return (
        f"You are taking over this project from another agent ({old}). Read the file {fname} in the project "
        "folder: it holds the chat so far. Then reply with a short summary of where things stand, in the "
        "language the user writes in there. Do not change anything yet, wait for the next message."
    )
