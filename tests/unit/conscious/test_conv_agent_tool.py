"""Contract tests for M83 — give the conv model a ``delegate_to_agent`` tool.

The folded conv model is a fast realtime model; for heavy work it can delegate
to a background agent (Hermes). M83 injects one tool into conv's registry that
submits a task, awaits the run to completion (bounded), and RETURNS the agent's
answer as its tool output — so the realtime tool-call protocol relays it back to
the model. ``install_agent_tool`` / ``remove_agent_tool`` add/restore exactly the
two registry globals, mirroring M79/M81.

We stub a fake ``core_tools`` module so the test doesn't need the conv app, and a
fake agent + ``selected_agent`` so the default runner can be exercised offline.
"""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from reachy_subconscious_expression_app.agents import AgentEvent, AgentRunHandle
from reachy_subconscious_expression_app.conscious import conv_agent_tool
from reachy_subconscious_expression_app.conscious.conv_agent_tool import (
    DELEGATE_TOOL_NAME,
    DelegateToAgentTool,
)


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    core.Tool = type("Tool", (), {})
    core.ToolDependencies = type("ToolDependencies", (), {})
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


class _FakeAgent:
    """Minimal Agent duck-type for the default-runner tests."""

    def __init__(self, name="hermes", *, events=(), final=None):
        self.name = name
        self._events = list(events)
        self._final = final or {"status": "completed", "output": "the answer"}
        self.submitted = []

    def is_configured(self):
        return True

    async def submit(self, *, input, session_id=None):
        self.submitted.append(input)
        return AgentRunHandle(run_id="run-1", agent_name=self.name, submitted_at=0.0)

    async def events(self, run_id):
        for ev in self._events:
            yield ev

    async def final(self, run_id):
        return self._final


# ---- tool behaviour ------------------------------------------------------


def test_tool_returns_done_with_output_on_success():
    async def _runner(task):
        return {"status": "done", "output": f"did: {task}"}

    tool = DelegateToAgentTool(runner=_runner)
    out = asyncio.run(tool(None, task="summarise the news"))
    assert out["status"] == "done"
    assert out["output"] == "did: summarise the news"


def test_tool_errors_when_task_missing():
    tool = DelegateToAgentTool(runner=lambda task: None)  # runner never reached
    out = asyncio.run(tool(None))
    assert out["status"] == "error"


def test_tool_passes_task_through_to_runner():
    seen = {}

    async def _runner(task):
        seen["task"] = task
        return {"status": "done", "output": "ok"}

    tool = DelegateToAgentTool(runner=_runner)
    asyncio.run(tool(None, task="  build me a plan  "))
    assert seen["task"] == "build me a plan"  # stripped


def test_tool_reports_error_when_runner_raises():
    async def _boom(task):
        raise RuntimeError("network down")

    tool = DelegateToAgentTool(runner=_boom)
    out = asyncio.run(tool(None, task="x"))
    assert out["status"] == "error"


def test_spec_shape_matches_conv_function_spec():
    spec = DelegateToAgentTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == DELEGATE_TOOL_NAME
    assert spec["parameters"]["type"] == "object"
    assert "task" in spec["parameters"]["properties"]
    assert spec["parameters"]["required"] == ["task"]


# ---- default runner ------------------------------------------------------


def test_default_runner_unavailable_when_no_agent(monkeypatch):
    class _None:
        name = "none"

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.agents.registry.selected_agent",
        lambda: _None(),
    )
    out = asyncio.run(conv_agent_tool._default_agent_runner("do a thing"))
    assert out["status"] == "unavailable"


def test_default_runner_returns_output_on_completed(monkeypatch):
    agent = _FakeAgent(
        events=[AgentEvent(event_type="completed")],
        final={"status": "completed", "output": "  42  "},
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.agents.registry.selected_agent",
        lambda: agent,
    )
    out = asyncio.run(conv_agent_tool._default_agent_runner("what is 6*7?"))
    assert out["status"] == "done"
    assert out["output"] == "42"  # stripped
    assert agent.submitted == ["what is 6*7?"]


def test_default_runner_reports_non_completed_status(monkeypatch):
    agent = _FakeAgent(
        events=[AgentEvent(event_type="failed")],
        final={"status": "failed", "error": "boom"},
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.agents.registry.selected_agent",
        lambda: agent,
    )
    out = asyncio.run(conv_agent_tool._default_agent_runner("x"))
    assert out["status"] == "failed"
    assert "boom" in out["detail"]


def test_default_runner_times_out_returns_working(monkeypatch):
    """If the run never reaches a terminal event within the timeout, the runner
    returns a 'working' status so the model can tell the user it's in progress."""
    monkeypatch.setenv("REACHY_AGENT_TOOL_TIMEOUT_S", "0.05")

    class _SlowAgent(_FakeAgent):
        async def events(self, run_id):
            await asyncio.sleep(5)  # never reaches a terminal before timeout
            return
            yield  # pragma: no cover

    agent = _SlowAgent()
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.agents.registry.selected_agent",
        lambda: agent,
    )
    out = asyncio.run(conv_agent_tool._default_agent_runner("long job"))
    assert out["status"] == "working"


# ---- install / remove ----------------------------------------------------


def test_install_adds_tool_to_both_globals(fake_core):
    token = conv_agent_tool.install_agent_tool()
    assert token is not None
    assert DELEGATE_TOOL_NAME in fake_core.ALL_TOOLS
    spec_names = {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    assert DELEGATE_TOOL_NAME in spec_names
    assert "camera" in fake_core.ALL_TOOLS
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_both_globals(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_agent_tool.install_agent_tool()
    conv_agent_tool.remove_agent_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_agent_tool.install_agent_tool()
    conv_agent_tool.install_agent_tool()  # second install over the first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count(DELEGATE_TOOL_NAME) == 1
    conv_agent_tool.remove_agent_tool(t1)
    assert DELEGATE_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_agent_tool.install_agent_tool() is None


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_agent_tool.remove_agent_tool(None)
    assert fake_core.ALL_TOOLS == before


def test_installed_tool_is_dispatchable(fake_core):
    """The instance placed in ALL_TOOLS is awaitable like conv expects."""
    async def _runner(task):
        return {"status": "done", "output": f"got {task}"}

    tool = DelegateToAgentTool(runner=_runner)
    conv_agent_tool.install_agent_tool(tool)
    looked_up = fake_core.ALL_TOOLS[DELEGATE_TOOL_NAME]
    out = asyncio.run(looked_up(None, task="ping"))
    assert out["status"] == "done"
    assert out["output"] == "got ping"

def test_install_adds_core_and_secondary_tools():
    import reachy_mini_conversation_app.tools.core_tools as core
    token = conv_agent_tool.install_agent_tool()
    try:
        assert "delegate_to_agent" in core.ALL_TOOLS
        assert "delegate_to_hermes_core" in core.ALL_TOOLS
        assert "delegate_to_hermes_secondary" in core.ALL_TOOLS
        names = [s.get("name") for s in core.ALL_TOOL_SPECS]
        assert "delegate_to_agent" in names
        assert "delegate_to_hermes_core" in names
        assert "delegate_to_hermes_secondary" in names
    finally:
        conv_agent_tool.remove_agent_tool(token)
