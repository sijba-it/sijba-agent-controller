"""selfupdate.update against real git repositories (a bare 'remote' and clones of it)."""
import asyncio
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import selfupdate  # noqa: E402


async def run(*cmd):
    p = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    out, _ = await p.communicate()
    return p.returncode, out.decode().strip()


def git(cwd, *args):
    subprocess.run(["git", "-C", str(cwd), "-c", "user.email=t@t", "-c", "user.name=t", *args],
                   check=True, capture_output=True)


def commit(cwd, name, text, msg):
    (Path(cwd) / name).write_text(text)
    git(cwd, "add", name)
    git(cwd, "commit", "-qm", msg)


@pytest.fixture
def repos(tmp_path):
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    work = tmp_path / "work"
    subprocess.run(["git", "clone", "-q", str(remote), str(work)], check=True, capture_output=True)
    commit(work, "controller.py", "v1\n", "first")
    git(work, "push", "-q", "-u", "origin", "main")
    mine = tmp_path / "installed"
    subprocess.run(["git", "clone", "-q", str(remote), str(mine)], check=True, capture_output=True)
    return work, mine


def go(repo, apply=True):
    return asyncio.run(selfupdate.update(repo, run, apply))


def test_up_to_date(repos):
    _, mine = repos
    msg, changed = go(mine)
    assert changed is False and msg.startswith("up to date")


def test_fast_forwards_and_lists_the_commits(repos):
    work, mine = repos
    commit(work, "controller.py", "v2\n", "Fix the cursor path")
    commit(work, "controller.py", "v3\n", "Add update command")
    git(work, "push", "-q")
    msg, changed = go(mine)
    assert changed is True and "2 commit(s)" in msg
    assert "- Add update command" in msg and "- Fix the cursor path" in msg
    assert (mine / "controller.py").read_text() == "v3\n"
    again, changed_again = go(mine)
    assert changed_again is False and again.startswith("up to date")


def test_check_only_changes_nothing(repos):
    work, mine = repos
    commit(work, "controller.py", "v2\n", "new")
    git(work, "push", "-q")
    msg, changed = go(mine, apply=False)
    assert changed is False and msg.startswith("update available") and "1 commit(s)" in msg
    assert (mine / "controller.py").read_text() == "v1\n"


def test_local_changes_in_the_way_are_reported_not_discarded(repos):
    work, mine = repos
    commit(work, "controller.py", "v2\n", "new")
    git(work, "push", "-q")
    (mine / "controller.py").write_text("my local edit\n")
    msg, changed = go(mine)
    assert changed is False and "cannot fast-forward" in msg and "git status" in msg
    assert (mine / "controller.py").read_text() == "my local edit\n"


def test_diverged_checkout_is_left_alone(repos):
    work, mine = repos
    commit(work, "other.py", "x\n", "upstream change")
    git(work, "push", "-q")
    commit(mine, "mine.py", "y\n", "local commit")
    msg, changed = go(mine)
    assert changed is False and msg.startswith("diverged")


def test_local_commits_only(repos):
    _, mine = repos
    commit(mine, "mine.py", "y\n", "local commit")
    msg, changed = go(mine)
    assert changed is False and "local commit(s)" in msg


def test_not_a_git_checkout(tmp_path):
    msg, changed = go(tmp_path)
    assert changed is False and "not a git checkout" in msg


def test_no_upstream_branch(tmp_path):
    subprocess.run(["git", "init", "-q", "-b", "main", str(tmp_path)], check=True)
    commit(tmp_path, "a", "1", "x")
    subprocess.run(["git", "-C", str(tmp_path), "remote", "add", "origin", str(tmp_path)], check=True)
    msg, changed = go(tmp_path)
    assert changed is False and ("no upstream" in msg or "fetch failed" in msg)
