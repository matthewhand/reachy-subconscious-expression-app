"""Give the conversation model delegation tools for Hermes instances (M83/M84).

Provides:
  - delegate_to_agent: Dynamic delegation to whichever agent is currently selected
  - delegate_to_hermes_core: Explicit delegation to Hermes Core (10.0.0.30) with MCP tools
  - delegate_to_hermes_secondary: Explicit delegation to Hermes Secondary (10.0.0.36)
  - submit_agent_task: Fire-and-forget background delegation with spoken notification
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from typing import Any, Awaitable, Callable, Dict

log = logging.getLogger("conscious.conv_agent")

DELEGATE_TOOL_NAME = "delegate_to_agent"
DELEGATE_CORE_TOOL_NAME = "delegate_to_hermes_core"
DELEGATE_SECONDARY_TOOL_NAME = "delegate_to_hermes_secondary"
SUBMIT_TOOL_NAME = "submit_agent_task"

DEFAULT_TOOL_TIMEOUT_S = 180.0

_DESCRIPTION_GENERIC = (
    "Delegate a self-contained task to a more capable background AI agent and "
    "wait for its answer. Use this for requests that need real work or fresh "
    "knowledge you can't answer from this conversation alone — research, "
    "multi-step reasoning, writing or running code, looking things up. The "
    "agent cannot see this conversation, so write a complete, standalone task "
    "description. Briefly tell the user you're looking into it before you call "
    "this; it may take a little while. You'll receive the agent's answer to "
    "relay back to the user in your own voice."
)

_DESCRIPTION_CORE = (
    "Delegate a task to Hermes Core (10.0.0.30). It has access to 10 MCP tools: "
    "OpenSwarm, Home Assistant smart home, Notion, Asana, WordPress, VirusTotal, "
    "WolframAlpha math, Brave web search, Kanban, and Notes. Use this whenever the "
    "user asks to look something up, search the web, control smart home, calculate "
    "complex math, or perform tasks requiring tools. Tell the user you are looking "
    "into it, then relay the returned answer in your own voice."
)

_DESCRIPTION_SECONDARY = (
    "Delegate a task to Hermes Secondary (10.0.0.36). Use for secondary opinions, "
    "auxiliary processing, DevOps, or background jobs. Tell the user you are looking "
    "into it, then relay the returned answer in your own voice."
)

_DESCRIPTION_SUBMIT = (
    "Submit a task to a capable background AI agent and return immediately — "
    "you won't wait for the answer here. Use this for tasks that will take a "
    "while (model warm-up, heavy research, long computation). Tell the user "
    "you've submitted it and Reachy will announce the result when it's ready. "
    "The agent cannot see this conversation, so write a complete, standalone "
    "task description. Results arrive via the notification system (spoken aloud)."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "task": {
            "type": "string",
            "description": (
                "The complete, self-contained task or question for the agent. "
                "Include all needed context — the agent can't see the chat."
            ),
        }
    },
    "required": ["task"],
}

_MOOD_FOR_STATUS: Dict[str, str] = {
    "done": "tool_call_succeeded",
    "error": "tool_call_failed",
    "failed": "tool_call_failed",
    "cancelled": "tool_call_failed",
}


def _record_mood_for_status(status: Any) -> None:
    kind = _MOOD_FOR_STATUS.get(status) if isinstance(status, str) else None
    if kind is None:
        return
    try:
        from ..expression.mood_state import record_event
        record_event(kind)
    except Exception:
        log.debug("mood record_event(%s) failed (non-fatal)", kind, exc_info=True)


def _tool_timeout_s() -> float:
    raw = os.environ.get("REACHY_AGENT_TOOL_TIMEOUT_S")
    if not raw:
        return DEFAULT_TOOL_TIMEOUT_S
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("REACHY_AGENT_TOOL_TIMEOUT_S=%r not numeric; using %.0f",
                    raw, DEFAULT_TOOL_TIMEOUT_S)
        return DEFAULT_TOOL_TIMEOUT_S


async def _consume_until_terminal(agent: Any, run_id: str) -> None:
    from ..agents import TERMINAL_EVENT_TYPES
    try:
        async for ev in agent.events(run_id):
            if ev.event_type in TERMINAL_EVENT_TYPES:
                return
    except Exception:
        log.warning("agent SSE stream dropped for run %s; will reconcile via final()",
                    run_id, exc_info=True)


def _create_agent_runner(target_agent_name: str | None = None) -> Callable[[str], Awaitable[Dict[str, Any]]]:
    async def _agent_runner(task: str) -> Dict[str, Any]:
        from ..agents.registry import _all_agents, selected_agent
        if target_agent_name:
            all_ag = _all_agents()
            agent = all_ag.get(target_agent_name)
            if not agent or not agent.is_configured():
                agent = selected_agent()
        else:
            agent = selected_agent()

        if getattr(agent, "name", "none") == "none":
            return {
                "status": "unavailable",
                "detail": (
                    "No background agent is configured right now. Tell the user you "
                    "cannot look that up until an agent endpoint is configured."
                ),
            }

        timeout = _tool_timeout_s()
        deadline = time.time() + timeout
        log.info("delegating to agent %r (timeout=%.0fs): %r", agent.name, timeout, task[:80])
        try:
            handle = await agent.submit(input=task)
        except Exception:
            log.exception("agent %s submit failed", agent.name)
            _record_mood_for_status("error")
            return {
                "status": "error",
                "detail": f"Could not reach the background agent ({agent.name}).",
            }

        try:
            await asyncio.wait_for(_consume_until_terminal(agent, handle.run_id), timeout=timeout)
        except asyncio.TimeoutError:
            pass

        # Poll final() until status is terminal or deadline reached
        final_data = {}
        status = "running"
        while time.time() < deadline:
            try:
                final_data = await agent.final(handle.run_id)
                status = final_data.get("status") or "unknown"
                if status not in ("running", "started", "pending", "unknown"):
                    break
            except Exception:
                pass
            await asyncio.sleep(0.5)

        if status in ("running", "started", "pending"):
            log.warning("agent %s run %s timed out after %.0fs", agent.name, handle.run_id, timeout)
            return {
                "status": "working",
                "detail": "The agent is still working on your task. Tell the user you'll update them once ready.",
            }

        _record_mood_for_status(status)

        if status == "completed":
            output = final_data.get("output") or final_data.get("result") or ""
            if isinstance(output, dict):
                output_text = output.get("content") or output.get("text") or str(output)
            elif isinstance(output, list):
                output_text = "\n".join(str(x) for x in output)
            else:
                output_text = str(output)
            return {"status": "done", "agent": agent.name, "output": output_text.strip() or "(empty response)"}

        return {
            "status": status,
            "agent": agent.name,
            "detail": final_data.get("error") or f"Agent finished with status: {status}",
        }

    return _agent_runner


_default_agent_runner = _create_agent_runner(None)
_core_agent_runner = _create_agent_runner("hermes_core")
_secondary_agent_runner = _create_agent_runner("hermes_secondary")


class DelegateToAgentTool:
    """Generic delegation tool using currently selected agent."""
    name = DELEGATE_TOOL_NAME
    description = _DESCRIPTION_GENERIC
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, runner: Callable[[str], Awaitable[Dict[str, Any]]] = _default_agent_runner) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided."}
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("sync")
        except Exception:
            pass
        try:
            return await self._runner(task)
        except Exception:
            log.exception("delegate_to_agent runner raised")
            return {"status": "error", "detail": "Could not execute task."}


class DelegateToCoreHermesTool:
    """Explicit delegation tool for Hermes Core (10.0.0.30)."""
    name = DELEGATE_CORE_TOOL_NAME
    description = _DESCRIPTION_CORE
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, runner: Callable[[str], Awaitable[Dict[str, Any]]] = _core_agent_runner) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided."}
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("sync_core")
        except Exception:
            pass
        try:
            return await self._runner(task)
        except Exception:
            log.exception("delegate_to_hermes_core runner raised")
            return {"status": "error", "detail": "Could not reach Hermes Core."}


class DelegateToSecondaryHermesTool:
    """Explicit delegation tool for Hermes Secondary (10.0.0.36)."""
    name = DELEGATE_SECONDARY_TOOL_NAME
    description = _DESCRIPTION_SECONDARY
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, runner: Callable[[str], Awaitable[Dict[str, Any]]] = _secondary_agent_runner) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided."}
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("sync_secondary")
        except Exception:
            pass
        try:
            return await self._runner(task)
        except Exception:
            log.exception("delegate_to_hermes_secondary runner raised")
            return {"status": "error", "detail": "Could not reach Hermes Secondary."}


async def _default_submit_runner(task: str) -> Dict[str, Any]:
    from ..agents.registry import selected_agent
    from ..agents import pending_runs
    agent = selected_agent()
    if getattr(agent, "name", "none") == "none":
        return {
            "status": "unavailable",
            "detail": "No background agent is configured. Tell the user you cannot submit tasks until configured.",
        }
    handle = await agent.submit(input=task)
    pending_runs.append(handle.run_id, task)
    log.info("submit_agent_task: run %s queued for async callback", handle.run_id)
    return {
        "status": "submitted",
        "run_id": handle.run_id,
        "detail": "Task submitted. Tell the user you have sent it off and Reachy will announce the result aloud once ready.",
    }


class SubmitAgentTaskTool:
    name = SUBMIT_TOOL_NAME
    description = _DESCRIPTION_SUBMIT
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, runner: Callable[[str], Awaitable[Dict[str, Any]]] = _default_submit_runner) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description, "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided."}
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("async")
        except Exception:
            pass
        try:
            return await self._runner(task)
        except Exception:
            log.exception("submit_agent_task runner raised")
            return {"status": "error", "detail": "Could not reach the background agent."}


def install_agent_tool(tool: DelegateToAgentTool | None = None):
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — agent-tool install skipped", exc_info=True)
        return None
    try:
        tool = tool or DelegateToAgentTool()
        core_tool = DelegateToCoreHermesTool()
        secondary_tool = DelegateToSecondaryHermesTool()

        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)

        core.ALL_TOOLS = {
            **core.ALL_TOOLS,
            DELEGATE_TOOL_NAME: tool,
            DELEGATE_CORE_TOOL_NAME: core_tool,
            DELEGATE_SECONDARY_TOOL_NAME: secondary_tool,
        }
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") not in (
            DELEGATE_TOOL_NAME, DELEGATE_CORE_TOOL_NAME, DELEGATE_SECONDARY_TOOL_NAME
        )]
        specs.append(tool.spec())
        specs.append(core_tool.spec())
        specs.append(secondary_tool.spec())
        core.ALL_TOOL_SPECS = specs

        log.info("installed conv delegate tools (%s, %s, %s)",
                 DELEGATE_TOOL_NAME, DELEGATE_CORE_TOOL_NAME, DELEGATE_SECONDARY_TOOL_NAME)
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("agent-tool install failed (non-fatal)")
        return None


def remove_agent_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv delegate tools")
    except Exception:
        log.debug("agent-tool remove failed (non-fatal)", exc_info=True)


def install_submit_agent_tool(tool: SubmitAgentTaskTool | None = None):
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — submit-tool install skipped", exc_info=True)
        return None
    try:
        tool = tool or SubmitAgentTaskTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, SUBMIT_TOOL_NAME: tool}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != SUBMIT_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv submit_agent_task tool")
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("submit-tool install failed (non-fatal)")
        return None


def remove_submit_agent_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv submit_agent_task tool")
    except Exception:
        log.debug("submit-tool remove failed (non-fatal)", exc_info=True)
