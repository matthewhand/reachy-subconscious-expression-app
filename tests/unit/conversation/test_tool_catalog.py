"""Shared conversation tool catalog — same list for realtime and local chat."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.conversation import tool_catalog


class FakeTool:
    name = "desk_ping"
    description = "Ping the desk."
    parameters_schema = {
        "type": "object",
        "properties": {"note": {"type": "string"}},
        "required": [],
    }

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps, **kwargs):
        return {"ok": True, "note": kwargs.get("note"), "deps": deps}


@pytest.fixture(autouse=True)
def _reset_catalog():
    tool_catalog.reset()
    yield
    tool_catalog.reset()


def test_register_and_dual_specs():
    tool_catalog.register(FakeTool())
    assert tool_catalog.names() == ["desk_ping"]
    rt = tool_catalog.realtime_specs()
    chat = tool_catalog.chat_completion_specs()
    assert rt[0]["type"] == "function"
    assert rt[0]["name"] == "desk_ping"
    assert "parameters" in rt[0]
    assert chat[0]["type"] == "function"
    assert chat[0]["function"]["name"] == "desk_ping"
    assert chat[0]["function"]["parameters"] == rt[0]["parameters"]


@pytest.mark.asyncio
async def test_dispatch_unknown_and_success():
    assert await tool_catalog.dispatch("nope") == {"error": "unknown tool: nope"}
    tool_catalog.register(FakeTool())
    out = await tool_catalog.dispatch("desk_ping", '{"note":"hi"}', deps="D")
    assert out == {"ok": True, "note": "hi", "deps": "D"}


def test_snapshot_from_core_copies_all_tools(monkeypatch):
    class Core:
        ALL_TOOLS = {"go_to_sleep": FakeTool(), "camera": FakeTool()}

    monkeypatch.setattr(tool_catalog, "_try_core", lambda: Core)
    n = tool_catalog.snapshot_from_core()
    assert n == 2
    assert set(tool_catalog.names()) == {"camera", "go_to_sleep"}
    tool_catalog.reset()
    assert tool_catalog.names() == []
