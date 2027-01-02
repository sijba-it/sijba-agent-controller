"""`switch`: run a project with another plugin and hand the conversation over."""
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("SIJBA_URL", "wss://test.invalid")
os.environ.setdefault("SIJBA_TOKEN", "test")
import apis  # noqa: E402
import catalog  # noqa: E402
import controller  # noqa: E402
import handoff  # noqa: E402
import registry  # noqa: E402

CHAT = [
    {"role": "user", "text": "Bau den Export", "ts": "t1"},
    {"role": "bot", "text": "Export ist fertig", "ts": "t2"},
]
SID = "0123abcd-session"


@pytest.fixture
def env(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(registry, "REGISTRY_FILE", tmp_path / "registry.json")
    monkeypatch.setattr(catalog, "CATALOG_FILE", tmp_path / "catalog.json")
    monkeypatch.setattr(apis, "APIS_FILE", tmp_path / "apis.json")
    monkeypatch.setattr(controller, "CLAUDE_CONFIG_FILE", home / ".claude.json")
    monkeypatch.setattr(controller, "HANDOFF_POLL", 0.01)
    monkeypatch.setattr(controller, "BACKOFF_BASE", 30.0)
    (tmp_path / "catalog.json").write_text(json.dumps({
        n: {"kind": "git", "url": "x"} for n in ("cursor", "claude-headless", "claude-remote-control")
    } | {"pi": {"kind": "docker", "image": "x", "api": "openrouter"}}))
    monkeypatch.setattr(catalog, "PLUGINS_DIR", tmp_path / "plugins")
    for name, fname in (("claude-headless", ".claude-headless.json"),
                        ("claude-remote-control", ".sijba-remote-control.json")):
        (tmp_path / "plugins" / name).mkdir(parents=True)
        (tmp_path / "plugins" / name / "sijba-plugin.json").write_text(json.dumps({"session": {
            "store": "claude-code", "file": fname, "transcript": "~/.claude/projects/{dir}/{id}.jsonl"}}))
    for attr in ("_procs", "_supervisors", "_intentional_stop"):
        monkeypatch.setattr(controller, attr, {})

    class Env:
        pass

    e = Env()
    e.work, e.home, e.spawned, e.posted, e.calls = work, home, [], [], []
    e.child = ["sleep", "60"]
    e.renamed, e.old_core = [], False

    async def fetched(*_):
        pass

    async def spawn(name, entry):
        e.spawned.append(entry["plugin"])
        proc = await asyncio.create_subprocess_exec(*e.child)
        controller._procs[name] = proc
        return proc

    def core(method, path, body=None):
        e.calls.append(path)
        if path.startswith("/api/transcript"):
            return {"messages": CHAT}
        if path == "/api/plugin/channels":
            # not there on the first poll, like a plugin that is still starting
            up = e.calls.count(path) > 1
            return [{"channel_id": "claude-remote-control:p x"}] if up else []
        if path == "/api/admin/channels/rename":
            if e.old_core:
                raise OSError("HTTP Error 404: Not Found")
            e.renamed.append((body["from"], body["to"], set(controller._procs)))
            return {}
        e.posted.append(body)
        return {"id": "1"}

    monkeypatch.setattr(controller, "ensure_fetched", fetched)
    monkeypatch.setattr(controller, "sync_git_plugin", fetched)
    monkeypatch.setattr(controller, "_spawn", spawn)
    monkeypatch.setattr(controller, "_core_request", core)
    return e


def run(env, command, old="cursor", wait=0.3):
    async def go():
        registry.add("p x", str(env.work), old)
        controller.start_supervising("p x")
        await asyncio.sleep(0.2)
        try:
            reply = await controller.dispatch_command(command)
            await asyncio.sleep(wait)
            return reply, set(controller._procs), set(controller._supervisors)
        finally:
            await controller._stop_supervising("p x")
    return asyncio.run(go())


def test_cursor_to_claude_hands_the_chat_over(env):
    subprocess.run(["git", "init", "-q", str(env.work)], check=True)
    reply, procs, sups = run(env, 'switch "p x" claude')
    assert "cursor → claude-remote-control" in reply
    assert env.spawned == ["cursor", "claude-remote-control"]
    assert procs == sups == {"p x"}
    path = env.work / ".sijba-handoff-p_x.md"
    text = path.read_text()
    assert text.index("Bau den Export") < text.index("Export ist fertig")
    assert path.stat().st_mode & 0o077 == 0
    status = subprocess.run(["git", "-C", str(env.work), "status", "--porcelain"], capture_output=True, text=True)
    assert status.stdout == ""
    assert env.renamed == [("cursor:p x", "claude-remote-control:p x", set())]  # while nobody is running
    assert len(env.posted) == 1
    assert env.posted[0]["target"] == "claude-remote-control:p x"
    assert path.name in env.posted[0]["text"]


def test_old_core_without_rename_still_switches(env):
    env.old_core = True
    reply, _, _ = run(env, 'switch "p x" claude')
    assert "stays under the old channel cursor:p x" in reply
    assert env.spawned == ["cursor", "claude-remote-control"] and len(env.posted) == 1


def test_switch_does_not_wait_for_the_crash_backoff(env):
    env.child = ["false"]
    _, _, _ = run(env, 'switch "p x" claude --no-context')
    assert env.spawned == ["cursor", "claude-remote-control"]


def test_claude_to_claude_keeps_the_session(env):
    (env.work / ".claude-headless.json").write_text(json.dumps({"session_id": SID}))
    (env.work / ".sijba-remote-control.json").write_text(json.dumps({"session_id": "old-one-123", "k": 1}))
    slug = "".join(c if c.isalnum() and c.isascii() else "-" for c in str(env.work.resolve()))
    store = env.home / ".claude" / "projects" / slug
    store.mkdir(parents=True)
    (store / f"{SID}.jsonl").write_text("{}\n")
    reply, _, _ = run(env, 'switch "p x" claude', old="claude-headless")
    assert "same session" in reply
    assert json.loads((env.work / ".sijba-remote-control.json").read_text()) == {"session_id": SID, "k": 1}
    assert env.calls == ["/api/admin/channels/rename"]


def test_missing_claude_transcript_falls_back_to_the_file(env):
    (env.work / ".claude-headless.json").write_text(json.dumps({"session_id": SID}))
    reply, _, _ = run(env, 'switch "p x" claude', old="claude-headless")
    assert ".sijba-handoff-p_x.md" in reply


def test_session_spec_rejects_paths_and_other_stores_do_not_match(tmp_path):
    def spec(**session):
        (tmp_path / "sijba-plugin.json").write_text(json.dumps({"session": session}))
        return handoff.session_spec(tmp_path)
    assert spec(store="a", file="../x.json") is None
    assert spec(store="a", file="/etc/x.json") is None
    assert spec(file="x.json") is None
    a, b = spec(store="a", file="x.json"), spec(store="b", file="y.json")
    (tmp_path / "x.json").write_text(json.dumps({"session_id": SID}))
    assert handoff.native_session(str(tmp_path), a, b) is None
    assert handoff.native_session(str(tmp_path), a, a) == SID
    assert handoff.native_session(str(tmp_path), None, a) is None


def test_no_context(env):
    reply, _, _ = run(env, 'switch "p x" claude --no-context')
    assert "none handed over" in reply
    assert env.calls == ["/api/admin/channels/rename"] and not list(env.work.glob(".sijba-handoff*"))


def test_unreadable_chat_leaves_the_old_agent_running(env, monkeypatch):
    def down(*_):
        raise OSError("down")
    monkeypatch.setattr(controller, "_core_request", down)
    reply, procs, _ = run(env, 'switch "p x" claude')
    assert "--no-context" in reply
    assert env.spawned == ["cursor"] and procs == {"p x"}
    assert registry.get("p x")["plugin"] == "cursor"


def test_api_follows_the_plugin_and_inject_is_revoked(env, monkeypatch):
    assert apis.get("openrouter")  # in the default apis.json
    revoked = []
    monkeypatch.setattr(controller, "cmd_allow_inject", lambda n, a: revoked.append((n, a)) or "ok")

    async def go():
        registry.add("p", str(env.work), "cursor")
        registry.set_can_inject("p", True)
        reply = await controller.cmd_switch("p", "pi", context=False)
        to_pi = registry.get("p")
        await controller.cmd_switch("p", "cursor", context=False)
        await controller._stop_supervising("p")
        return reply, to_pi, registry.get("p")
    reply, to_pi, back = asyncio.run(go())
    assert to_pi["api"] == "openrouter" and "can_inject" not in to_pi
    assert revoked == [("p", False)] and "allow-inject p true" in reply
    assert back["api"] is None


def test_refusals(env):
    registry.add("p", str(env.work), "cursor")
    sw = lambda *a: asyncio.run(controller.cmd_switch(*a))  # noqa: E731
    assert "No such project" in sw("nope", "claude")
    assert "Unknown plugin" in sw("p", "nope")
    assert "already runs" in sw("p", "cursor")
    registry.set_status("p", "paused")
    assert "restore" in sw("p", "claude")
    assert asyncio.run(controller.dispatch_command("switch p von cursor auf claude")) is None


def test_long_chat_keeps_the_newest_part():
    msgs = [{"role": "user", "text": f"m{i} " + "x" * 5000, "ts": "t"} for i in range(50)]
    text = handoff.render("p", "cursor", "pi", msgs)
    assert "m49 " in text and "m0 " not in text and "left out" in text
    assert len(text) < handoff.MAX_CHARS + 1000
    assert handoff.render("p", "cursor", "pi", []) == ""
