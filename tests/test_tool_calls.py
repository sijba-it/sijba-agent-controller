"""The reply to a free-text request lists the tool calls that were really made."""
import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("SIJBA_URL", "wss://test.invalid")
os.environ.setdefault("SIJBA_TOKEN", "test")
import controller  # noqa: E402


def call(tool, **args):
    return {"content": None, "tool_calls": [
        {"id": "1", "function": {"name": tool, "arguments": json.dumps(args)}}]}


@pytest.fixture
def llm(monkeypatch):
    def setup(*answers):
        queue = list(answers)
        monkeypatch.setattr(controller, "LLM_API_KEY", "k")
        monkeypatch.setattr(controller, "_llm_history", [])
        monkeypatch.setattr(controller, "_post", lambda *_: {"choices": [{"message": queue.pop(0)}]})
        monkeypatch.setattr(controller, "_TOOL_IMPL", {
            "list_projects": lambda **_: "- a\n- b\n- c",
            "archive_project": lambda **kw: f"{kw['name']} archived.",
            "broken": lambda **_: 1 / 0,
        })
        return asyncio.run(controller.run_llm_turn("x"))
    return setup


def test_calls_are_listed_below_the_reply_but_not_in_the_history(llm):
    reply = llm(call("list_projects"), call("archive_project", name="Recherche"), call("broken"), {"content": "Done."})
    assert reply.startswith("Done.\n\n**Tool calls:**\n")
    assert "- `list_projects()` → - a (+2 lines)" in reply
    assert "- `archive_project(name=Recherche)` → Recherche archived." in reply
    assert "- `broken()` → error:" in reply
    assert controller._llm_history[-1]["content"] == "Done."


def test_listed_when_the_turn_gives_up(llm):
    reply = llm(*[call("archive_project", name="p")] * 5)
    assert "Gave up" in reply and reply.count("archive_project") == 5


def test_no_list_without_calls(llm):
    assert llm({"content": "Hi"}) == "Hi"
