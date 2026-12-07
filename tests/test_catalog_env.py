"""Catalog env values are resolved for the user the controller runs as."""
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import catalog  # noqa: E402


def test_tilde_and_home_follow_the_current_user(monkeypatch):
    monkeypatch.setenv("HOME", "/home/jbartl")
    out = catalog.expand_env({
        "CURSOR_CMD": "~/.local/bin/cursor-agent",
        "A": "$HOME/bin/x",
        "B": "${HOME}/bin/y",
        "PLAIN": "1",
    })
    assert out == {"CURSOR_CMD": "/home/jbartl/.local/bin/cursor-agent",
                   "A": "/home/jbartl/bin/x", "B": "/home/jbartl/bin/y", "PLAIN": "1"}


def test_only_a_leading_tilde_and_home_are_touched(monkeypatch):
    monkeypatch.setenv("HOME", "/home/u")
    out = catalog.expand_env({"K": "a~b", "KEY": "pa$$word", "N": 5, "OTHER": "$USER"})
    assert out == {"K": "a~b", "KEY": "pa$$word", "N": 5, "OTHER": "$USER"}


def test_none_and_empty():
    assert catalog.expand_env(None) == {}
    assert catalog.expand_env({}) == {}


def test_shipped_catalog_names_nobodys_home():
    data = json.loads((ROOT / "catalog.json").read_text())
    text = json.dumps(data)
    assert "/home/" not in text
    for entry in data.values():
        for key, val in (entry.get("env") or {}).items():
            if key.endswith("_CMD"):
                assert val.startswith("~/") or not os.path.isabs(val), (key, val)
