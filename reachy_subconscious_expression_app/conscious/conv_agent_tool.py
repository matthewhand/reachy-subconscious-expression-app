"""Give the conversation model a ``delegate_to_agent`` tool (M83).

The folded conv model is a fast, conversational realtime model — great at
talking, weak at real work (research, multi-step tasks, code, fresh lookups).
M34 already built a *background agent* backend ("Hermes") that can do that
heavier work, but until now it was only reachable from the WebUI, fire-and-
forget, and its result could only come back asynchronously. In the folded loop
that async inject-back path is dead (nothing writes the conv heartbeat and the
vendor app has no inject-file reader), so a fire-and-forget tool would let the
model start a job and never hear the answer.

M83 closes the loop the simple, robust way: the realtime tool-call protocol is
already a round-trip — ``_dispatch_tool_call`` does ``await tool(deps, **args)``
and feeds the returned dict back to the model as the function output, which it
then speaks. So this tool *awaits the agent run to completion* (bounded by a
timeout) and **returns the agent's answer as its tool output**. No heartbeat, no
inject-file reader, no vendor edits — the model receives the result directly.

Awaiting is non-blocking for the event loop: the agent client uses async httpx,
so audio/other coroutines keep running while we wait on the network. The model
should tell the user "let me look into that" before/at the call, then relay the
returned answer.

Installed at the same loose seam as M79's tool *strip* and M81's ``go_to_sleep``
*inject*: we add the tool to conv's two registry globals for the session and
restore them after — never editing the vendor package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the model.

The tool imports cleanly without the conv app installed and is unit-testable
against a fake ``core_tools`` and a fake agent runner.

Future (separate milestone): for genuinely long jobs, fall back to async
delivery — spawn the run, return "working…", and route the result via the M20
notification queue (or a real conv inject-reader). v1 keeps it synchronous.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any, Awaitable, Callable, Dict

log = logging.getLogger("conscious.conv_agent")

DELEGATE_TOOL_NAME = "delegate_to_agent"

# Default ceiling on how long the tool waits for the agent before returning a
# "still working" message. Kept modest so the conversation isn't left hanging.
DEFAULT_TOOL_TIMEOUT_S = 180.0

_DESCRIPTION = (
    "Delegate a self-contained task to a more capable background AI agent and "
    "wait for its answer. Use this for requests that need real work or fresh "
    "knowledge you can't answer from this conversation alone — research, "
    "multi-step reasoning, writing or running code, looking things up. The "
    "agent cannot see this conversation, so write a complete, standalone task "
    "description. Briefly tell the user you're looking into it before you call "
    "this; it may take a little while. You'll receive the agent's answer to "
    "relay back to the user in your own voice."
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


# M27 — tool-completion statuses mapped to a mood event. "working" and
# "unavailable" are neutral (neither a success nor a failure of real work),
# so they record nothing.
_MOOD_FOR_STATUS: Dict[str, str] = {
    "done":      "tool_call_succeeded",
    "error":     "tool_call_failed",
    "failed":    "tool_call_failed",
    "cancelled": "tool_call_failed",
}


def _record_mood_for_status(status: Any) -> None:
    """M27 — nudge the live mood from the delegation outcome. Best-effort
    bookkeeping, same contract as the activity diary: a mood failure must
    never break the tool round-trip."""
    kind = _MOOD_FOR_STATUS.get(status) if isinstance(status, str) else None
    if kind is None:
        return
    try:
        from ..expression.mood_state import record_event
        record_event(kind)
    except Exception:
        log.debug("mood record_event(%s) failed (non-fatal)", kind,
                  exc_info=True)


def _tool_timeout_s() -> float:
    """How long to wait for the agent. Env REACHY_AGENT_TOOL_TIMEOUT_S overrides."""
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
    """Drain the agent's SSE stream until a terminal event (or the stream
    closes / drops). Progress events are logged; ``final()`` is authoritative,
    so a dropped stream is fine — the caller reconciles afterward."""
    from ..agents import TERMINAL_EVENT_TYPES

    try:
        async for ev in agent.events(run_id):
            if ev.event_type in TERMINAL_EVENT_TYPES:
                return
    except Exception:
        log.warning("agent SSE stream dropped for run %s; will reconcile via "
                    "final()", run_id, exc_info=True)


async def _default_agent_runner(task: str) -> Dict[str, Any]:
    """Submit ``task`` to the selected agent and drive it to completion.

    Returns a result dict the tool maps straight to its function output:
      * ``{"status": "done", "output": <answer>}``
      * ``{"status": "unavailable", "detail": ...}``  (no agent configured)
      * ``{"status": "working", "detail": ...}``       (timed out, still running)
      * ``{"status": <other>, "detail": ...}``         (failed/cancelled/empty)
    """
    from ..agents.registry import selected_agent

    agent = selected_agent()
    if getattr(agent, "name", "none") == "none":
        return {
            "status": "unavailable",
            "detail": (
                "No background agent is configured right now. Tell the user you "
                "can't delegate tasks until one is set up."
            ),
        }

    handle = await agent.submit(input=task)
    timeout_s = _tool_timeout_s()
    try:
        await asyncio.wait_for(
            _consume_until_terminal(agent, handle.run_id), timeout=timeout_s
        )
    except asyncio.TimeoutError:
        log.info("delegate_to_agent: run %s still running after %.0fs",
                 handle.run_id, timeout_s)
        return {
            "status": "working",
            "detail": (
                "The agent is still working on it — this one's taking a while. "
                "Let the user know it's in progress and you'll share the result "
                "when it's ready."
            ),
        }

    final = await agent.final(handle.run_id)
    status = final.get("status") or "unknown"
    output = (final.get("output") or "").strip()
    if status == "completed" and output:
        return {"status": "done", "output": output}
    return {
        "status": status,
        "detail": final.get("error") or "the agent finished without an answer",
    }


class DelegateToAgentTool:
    """A conv-compatible tool that delegates a task to a background agent and
    returns its answer. Matches conv's ``Tool`` duck-type (async ``__call__``
    + ``spec()``) without importing conv's base, so it stays import-safe."""

    name = DELEGATE_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(
        self,
        runner: Callable[[str], Awaitable[Dict[str, Any]]] = _default_agent_runner,
    ) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided to delegate."}
        log.info(
            "agent_tool_choice tool=%s path=blocking task_chars=%d",
            DELEGATE_TOOL_NAME, len(task),
        )
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("blocking")
        except Exception:
            pass
        log.info("delegate_to_agent: delegating task (%d chars)", len(task))
        try:
            result = await self._runner(task)
        except Exception:
            log.exception("delegate_to_agent: runner raised")
            result = {
                "status": "error",
                "detail": "Could not reach the background agent.",
            }
        # M27 — record the completion outcome on the live mood (succeeded /
        # failed); neutral statuses record nothing. Never raises.
        _record_mood_for_status(result.get("status") if isinstance(result, dict)
                                else None)
        return result


def install_agent_tool(tool: DelegateToAgentTool | None = None):
    """Add the ``delegate_to_agent`` tool to conv's registry for this session.

    Returns an opaque restore token (saved registry globals) for
    :func:`remove_agent_tool`, or ``None`` if conv's tool module could not be
    imported (best-effort — must never block the conv loop).
    """
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — agent-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or DelegateToAgentTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, DELEGATE_TOOL_NAME: tool}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != DELEGATE_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv delegate_to_agent tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("agent-tool install failed (non-fatal)")
        return None


def remove_agent_tool(token) -> None:
    """Restore conv's registry from an :func:`install_agent_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv delegate_to_agent tool")
    except Exception:
        log.debug("agent-tool remove failed (non-fatal)", exc_info=True)


# ---------------------------------------------------------------------------
# SubmitAgentTaskTool — fire-and-forget variant (M84)
#
# Unlike DelegateToAgentTool (which blocks until the run finishes),
# this tool submits the task, records the run_id in pending_agent_runs.json,
# and returns immediately. Guardian's _agent_run_watcher_loop polls that
# file and delivers the result as a notification (TTS + WebUI) once done.
#
# Install/remove mirrors the existing pattern so the conv manager can use
# one try/finally to clean up both tools.
# ---------------------------------------------------------------------------

SUBMIT_TOOL_NAME = "submit_agent_task"

_SUBMIT_DESCRIPTION = (
    "Submit a task to a capable background AI agent and return immediately — "
    "you won't wait for the answer here. Use this for tasks that will take a "
    "while (model warm-up, heavy research, long computation). Tell the user "
    "you've submitted it and Reachy will announce the result when it's ready. "
    "The agent cannot see this conversation, so write a complete, standalone "
    "task description. Results arrive via the notification system (spoken aloud)."
)
# Two overlapping delegation tools remain by design (debt D3):
#   - delegate_to_agent  — blocks up to 180 s, returns inline
#   - submit_agent_task  — returns at once; result later via notification
# Descriptions steer the model; we also log tool choice at install/call time
# so operators can see which path is used before consolidating (A/B/C later).

_SUBMIT_PARAMETERS_SCHEMA: Dict[str, Any] = {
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


async def _default_submit_runner(task: str) -> Dict[str, Any]:
    """Submit to the agent and record the run_id in pending_runs. Returns
    immediately — does not wait for the run to complete."""
    from ..agents.registry import selected_agent
    from ..agents import pending_runs

    agent = selected_agent()
    if getattr(agent, "name", "none") == "none":
        return {
            "status": "unavailable",
            "detail": (
                "No background agent is configured. Tell the user you can't "
                "submit tasks until one is set up in the WebUI."
            ),
        }

    handle = await agent.submit(input=task)
    pending_runs.append(handle.run_id, task)
    log.info("submit_agent_task: run %s queued for async callback", handle.run_id)
    return {
        "status": "submitted",
        "run_id": handle.run_id,
        "detail": (
            "Task submitted. Tell the user you've sent it off and Reachy will "
            "announce the result aloud when the agent finishes."
        ),
    }


class SubmitAgentTaskTool:
    """Fire-and-forget conv tool. Submits to the agent and returns at once;
    the guardian's run-watcher delivers the answer via the notification queue."""

    name = SUBMIT_TOOL_NAME
    description = _SUBMIT_DESCRIPTION
    parameters_schema = _SUBMIT_PARAMETERS_SCHEMA

    def __init__(
        self,
        runner: Callable[[str], Awaitable[Dict[str, Any]]] = _default_submit_runner,
    ) -> None:
        self._runner = runner

    def spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        task = str(kwargs.get("task") or "").strip()
        if not task:
            return {"status": "error", "detail": "No task was provided."}
        log.info(
            "agent_tool_choice tool=%s path=async task_chars=%d",
            SUBMIT_TOOL_NAME, len(task),
        )
        try:
            from .agent_tool_usage import record as _record_tool_choice
            _record_tool_choice("async")
        except Exception:
            pass
        log.info("submit_agent_task: submitting (%d chars)", len(task))
        try:
            return await self._runner(task)
        except Exception:
            log.exception("submit_agent_task: runner raised")
            return {
                "status": "error",
                "detail": "Could not reach the background agent.",
            }


def install_submit_agent_tool(tool: SubmitAgentTaskTool | None = None):
    """Add ``submit_agent_task`` to conv's registry for this session.
    Returns a restore token for :func:`remove_submit_agent_tool`, or ``None``."""
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — submit-tool install skipped",
                  exc_info=True)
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
    """Restore conv's registry from an :func:`install_submit_agent_tool` token.
    Safe with ``None``."""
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
