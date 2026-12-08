"""selfupdate.update against a fake GitHub release (no network)."""
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import selfupdate  # noqa: E402


def tarball(files: dict, extra=None) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as t:
        for name, text in files.items():
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            t.addfile(ti, io.BytesIO(data))
        if extra:
            extra(t)
    return buf.getvalue()


class Release:
    """What GitHub would serve for the latest release."""

    def __init__(self, tag, files, body="", tamper=False, extra=None, no_sha=False):
        blob = tarball(files, extra)
        self.urls = {selfupdate.API: json.dumps({
            "tag_name": tag, "body": body,
            "assets": [{"name": "c.tar.gz", "browser_download_url": "u/c.tar.gz"}]
                      + ([] if no_sha else [{"name": "c.tar.gz.sha256", "browser_download_url": "u/c.sha"}])}).encode(),
            "u/c.tar.gz": blob,
            "u/c.sha": (("0" * 64 if tamper else hashlib.sha256(blob).hexdigest()) + "  c.tar.gz\n").encode()}

    def fetch(self, url):
        return self.urls[url]


FILES2 = {"controller.py": "print('v2')\n", "VERSION": "v1.2\n", "catalog.json": '{"new": 1}\n', "README.md": "r2\n"}


@pytest.fixture
def repo(tmp_path):
    (tmp_path / "controller.py").write_text("print('v1')\n")
    (tmp_path / "VERSION").write_text("v1.1\n")
    (tmp_path / "registry.json").write_text('{"keep": "me"}')
    (tmp_path / "catalog.json").write_text('{"mine": 1}\n')
    return tmp_path


def go(repo, rel, apply=True):
    import asyncio
    return asyncio.run(selfupdate.update(repo, apply, rel.fetch))


def test_up_to_date(repo):
    msg, changed = go(repo, Release("v1.1", FILES2))
    assert changed is False and msg.startswith("up to date (v1.1)")


def test_check_only_reports_and_changes_nothing(repo):
    msg, changed = go(repo, Release("v1.2", FILES2, body="Fix the thing"), apply=False)
    assert changed is False and "v1.1 -> v1.2" in msg and "Fix the thing" in msg
    assert (repo / "controller.py").read_text() == "print('v1')\n"


def test_updates_code_keeps_state_and_backs_up(repo):
    msg, changed = go(repo, Release("v1.2", FILES2))
    assert changed is True and "v1.1 -> v1.2" in msg
    assert (repo / "controller.py").read_text() == "print('v2')\n"
    assert (repo / "registry.json").read_text() == '{"keep": "me"}'
    assert (repo / ".update-backup" / "v1.1" / "controller.py").read_text() == "print('v1')\n"
    assert selfupdate.installed_version(repo) == "v1.2"


def test_first_update_keeps_a_local_catalog(repo):
    msg, _ = go(repo, Release("v1.2", FILES2))
    assert (repo / "catalog.json").read_text() == '{"mine": 1}\n'
    assert (repo / "catalog.json.new").read_text() == '{"new": 1}\n' and "catalog.json" in msg


def test_locally_edited_file_is_kept_on_later_updates(repo):
    go(repo, Release("v1.2", FILES2))
    (repo / "README.md").write_text("edited by me\n")
    files3 = dict(FILES2, **{"VERSION": "v1.3\n", "README.md": "r3\n"})
    msg, changed = go(repo, Release("v1.3", files3))
    assert changed is True and (repo / "README.md").read_text() == "edited by me\n"
    assert (repo / "README.md.new").read_text() == "r3\n" and "README.md" in msg


def test_bad_checksum_is_refused(repo):
    msg, changed = go(repo, Release("v1.2", FILES2, tamper=True))
    assert changed is False and "checksum" in msg
    assert (repo / "controller.py").read_text() == "print('v1')\n"


def test_release_without_sha256_is_refused(repo):
    msg, changed = go(repo, Release("v1.2", FILES2, no_sha=True))
    assert changed is False and ".sha256" in msg


def test_broken_python_is_refused(repo):
    msg, changed = go(repo, Release("v1.2", dict(FILES2, **{"controller.py": "def (:\n"})))
    assert changed is False and "does not compile" in msg
    assert (repo / "controller.py").read_text() == "print('v1')\n"


def test_unsafe_tarball_paths_are_refused(repo):
    msg, changed = go(repo, Release("v1.2", {**FILES2, "../evil.py": "x=1\n"}))
    assert changed is False and "unsafe" in msg and not (repo.parent / "evil.py").exists()


def test_state_files_in_a_tarball_are_ignored(repo):
    go(repo, Release("v1.2", {**FILES2, "registry.json": "{}", "_plugins/x.py": "x=1\n"}))
    assert (repo / "registry.json").read_text() == '{"keep": "me"}' and not (repo / "_plugins").exists()


def test_unreachable_github_is_reported(repo):
    def boom(_url):
        raise OSError("offline")
    import asyncio
    msg, changed = asyncio.run(selfupdate.update(repo, True, boom))
    assert changed is False and "could not reach GitHub" in msg


def test_unversioned_install_updates_to_the_latest(tmp_path):
    (tmp_path / "controller.py").write_text("print('old')\n")
    msg, changed = go(tmp_path, Release("v1.2", FILES2))
    assert changed is True and "unversioned install" in msg
