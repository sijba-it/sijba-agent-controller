"""Self-update of the controller's own checkout (git fast-forward from its upstream branch).

`controller update` fetches and fast-forwards; `controller update --check` only reports what is
waiting. It never merges, rebases or discards anything: if the checkout has local changes that
collide, or has diverged from upstream, it says so and leaves the code as it is. Plugins are
updated separately (`pull`). The caller restarts the process after a successful update.
"""
from __future__ import annotations

from pathlib import Path
from typing import Awaitable, Callable

Run = Callable[..., Awaitable[tuple[int, str]]]  # async (*cmd) -> (exit code, combined output)


async def update(repo: Path, run: Run, apply: bool = True) -> tuple[str, bool]:
    """-> (message for the chat, whether the code changed)."""
    if not (repo / ".git").exists():
        return f"{repo} is not a git checkout (installed from an archive?): update it by hand.", False
    git = ("git", "-C", str(repo))
    code, out = await run(*git, "fetch", "-q", "origin")
    if code:
        return f"fetch failed: {out[:200] or f'git exit {code}'}", False
    code, upstream = await run(*git, "rev-parse", "--short", "@{u}")
    if code:
        return "this checkout has no upstream branch to update from.", False
    _, current = await run(*git, "rev-parse", "--short", "HEAD")
    if current == upstream:
        return f"up to date ({current}).", False
    _, counts = await run(*git, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    try:
        ahead, behind = (int(n) for n in counts.split())
    except ValueError:
        return f"could not compare {current} with {upstream}: {counts[:100]}", False
    if behind == 0:
        return f"{current} has {ahead} local commit(s) that are not upstream; nothing new to fetch.", False
    if ahead:
        return (f"diverged: {ahead} local commit(s) and {behind} new upstream commit(s). "
                f"Not changing anything; resolve it by hand in {repo}."), False
    _, log = await run(*git, "log", "--format=%s", "-n", "8", "HEAD..@{u}")
    subjects = "\n".join(f"- {line}" for line in log.splitlines())
    more = f"\n(+{behind - 8} more)" if behind > 8 else ""
    if not apply:
        return f"update available: {current} -> {upstream}, {behind} commit(s):\n{subjects}{more}", False
    code, out = await run(*git, "merge", "--ff-only", "-q", "@{u}")
    if code:
        return (f"cannot fast-forward: {out[:300] or f'git exit {code}'}\n"
                f"Local changes in {repo} (e.g. catalog.json) are in the way: `git status` there, then "
                f"stash or discard them."), False
    return f"updated {current} -> {upstream}, {behind} commit(s):\n{subjects}{more}", True
