"""Self-update of the controller from GitHub Releases (no git clone involved).

`update` looks at the latest release of the upstream repo, downloads its tarball, checks the sha256 that
the release publishes next to it, and copies the code over the installed files. `update --check` only
reports what is waiting. The caller restarts the process after a successful update.

What it never touches: local state (registry.json, apis.json, _plugins/, _logs/, .venv/) - none of it is
in a release. A file that was edited locally since the last update (typically catalog.json after a
`catalog add`) is kept, and the new version is saved next to it as `<file>.new`. Every file that is
replaced is first copied to `.update-backup/<old version>/`. Plugins are updated separately (`pull`).

A release is named `v1.<n>` (n = number of commits on main when it was built); the tarball contains a
`VERSION` file with that tag. Override the source with SIJBA_UPDATE_REPO (default sijba-it/sijba-agent-controller).
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import py_compile
import re
import shutil
import tarfile
import tempfile
import urllib.request
from pathlib import Path
from typing import Callable, Optional

REPO = os.environ.get("SIJBA_UPDATE_REPO", "sijba-it/sijba-agent-controller")
API = f"https://api.github.com/repos/{REPO}/releases/latest"
STATE_FILE = ".release.json"       # {"version": "v1.47", "files": {"controller.py": "<sha256>", ...}}
MAX_BYTES = 20 * 1024 * 1024
# Never part of an update, whatever a tarball contains.
PROTECTED = ("registry.json", "apis.json", ".release.json", ".venv/", "_plugins/", "_logs/", ".update-backup/", ".git/")

Fetch = Callable[[str], bytes]


def _http_get(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json",
                                               "User-Agent": "sijba-agent-controller-selfupdate"})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise ValueError(f"{url}: larger than {MAX_BYTES // 1024 // 1024} MB")
    return data


def _num(version: str) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", version or "")) or (0,)


def installed_version(repo: Path) -> str:
    for name in (STATE_FILE, "VERSION"):
        try:
            text = (repo / name).read_text().strip()
        except OSError:
            continue
        if name == STATE_FILE:
            try:
                return str(json.loads(text).get("version") or "")
            except ValueError:
                continue
        if text:
            return text
    return ""


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _read_state(repo: Path) -> dict:
    try:
        return json.loads((repo / STATE_FILE).read_text()).get("files", {})
    except (OSError, ValueError, AttributeError):
        return {}


def _members(tar: tarfile.TarFile) -> dict[str, bytes]:
    """The regular files of a release tarball, validated: no links, no absolute or parent paths."""
    out: dict[str, bytes] = {}
    for m in tar.getmembers():
        if m.isdir():
            continue
        name = m.name[2:] if m.name.startswith("./") else m.name
        if not m.isreg() or name.startswith("/") or ".." in Path(name).parts:
            raise ValueError(f"unsafe entry in the release tarball: {m.name!r}")
        if any(name == p.rstrip("/") or name.startswith(p) for p in PROTECTED):
            continue
        f = tar.extractfile(m)
        out[name] = f.read() if f else b""
    return out


def _check_python(files: dict[str, bytes]) -> Optional[str]:
    if "controller.py" not in files or "VERSION" not in files:
        return "the release has no controller.py / VERSION"
    with tempfile.TemporaryDirectory() as tmp:
        for name, data in files.items():
            if name.endswith(".py"):
                p = Path(tmp) / Path(name).name
                p.write_bytes(data)
                try:
                    py_compile.compile(str(p), doraise=True)
                except py_compile.PyCompileError as exc:
                    return f"{name} does not compile: {str(exc)[:200]}"
    return None


def _apply(repo: Path, files: dict[str, bytes], old: str, new: str) -> tuple[list[str], list[str]]:
    """Copy `files` over `repo`. -> (names written, names kept because they were edited locally)."""
    recorded = _read_state(repo)
    backup = repo / ".update-backup" / (old or "before-first-release")
    written, kept = [], []
    for name, data in sorted(files.items()):
        dest = repo / name
        if dest.is_file():
            local = _sha(dest.read_bytes())
            if local == _sha(data):
                written.append(name)
                continue
            if name in recorded and recorded[name] != local:
                (repo / (name + ".new")).write_bytes(data)  # edited since the last update: keep theirs
                kept.append(name)
                continue
            if name not in recorded and name == "catalog.json":
                (repo / (name + ".new")).write_bytes(data)  # first update, cannot tell: keep theirs
                kept.append(name)
                continue
            (backup / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(dest, backup / name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".tmp-update")
        tmp.write_bytes(data)
        if name.endswith((".sh",)):
            tmp.chmod(0o755)
        os.replace(tmp, dest)
        written.append(name)
    state = {"version": new, "files": {n: _sha(d) for n, d in files.items()}}
    (repo / STATE_FILE).write_text(json.dumps(state, indent=1) + "\n")
    return written, kept


def _notes(body: str) -> str:
    lines = [ln.strip() for ln in (body or "").splitlines() if ln.strip()][:8]
    return "\n".join(lines)


def _update_sync(repo: Path, apply: bool, fetch: Fetch) -> tuple[str, bool]:
    try:
        release = json.loads(fetch(API))
    except Exception as exc:
        return f"could not reach GitHub releases ({REPO}): {str(exc)[:200]}", False
    tag = str(release.get("tag_name") or "")
    have = installed_version(repo)
    if not tag:
        return f"no release found for {REPO}.", False
    if have and _num(tag) <= _num(have):
        return f"up to date ({have}).", False
    notes = _notes(release.get("body") or "")
    head = f"update available: {have or 'unversioned install'} -> {tag}" + (f"\n{notes}" if notes else "")
    if not apply:
        return head, False
    assets = {a.get("name"): a.get("browser_download_url") for a in release.get("assets") or []}
    tarname = next((n for n in assets if n and n.endswith(".tar.gz")), None)
    shaname = f"{tarname}.sha256" if tarname else None
    if not tarname or shaname not in assets:
        return f"release {tag} has no tarball with a .sha256 next to it; not updating.", False
    try:
        blob = fetch(assets[tarname])
        want = fetch(assets[shaname]).decode().split()[0].lower()
    except Exception as exc:
        return f"download of {tag} failed: {str(exc)[:200]}", False
    if _sha(blob) != want:
        return f"checksum of {tarname} does not match the published one; not updating.", False
    try:
        with tarfile.open(fileobj=io.BytesIO(blob), mode="r:gz") as tar:
            files = _members(tar)
    except (tarfile.TarError, ValueError, OSError) as exc:
        return f"cannot read {tarname}: {str(exc)[:200]}", False
    problem = _check_python(files)
    if problem:
        return f"release {tag} rejected: {problem}", False
    written, kept = _apply(repo, files, have, tag)
    msg = f"updated {have or 'unversioned install'} -> {tag} ({len(written)} file(s))" + (f"\n{notes}" if notes else "")
    if kept:
        msg += ("\nkept your local version of: " + ", ".join(kept)
                + " (the new one is saved as <file>.new; merge by hand when you want it)")
    return msg + f"\nreplaced files are backed up in .update-backup/{have or 'before-first-release'}/", True


async def update(repo: Path, apply: bool = True, fetch: Fetch = _http_get) -> tuple[str, bool]:
    """-> (message for the chat, whether the code changed)."""
    return await asyncio.to_thread(_update_sync, repo, apply, fetch)
