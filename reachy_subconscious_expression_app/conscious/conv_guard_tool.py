"""Give the conversation model an ``enter_guard`` tool.

Sleep already has ``go_to_sleep`` (M81). Guard did not: if the user said
"keep watch" / "go on patrol" the model could only *describe* Guard. This
writes the same ``enter_guard`` verb the WebUI uses; the guardian poll
loop stops chat and starts the patrol. The model never touches motors.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

log = logging.getLogger("conscious.conv_guard")

GUARD_TOOL_NAME = "enter_guard"

_DESCRIPTION = (
    "Leave this conversation and put the robot into Guard mode: it patrols "
    "the room with the camera, watches for people, and will alert if it "
    "sees someone. Call this when the user asks you to keep watch, stand "
    "guard, go on patrol, or otherwise clearly wants Guard mode — not for "
    "a quick look (use the camera tool) and not to end the day (use "
    "go_to_sleep). Say a brief acknowledgement before or as you call this."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "reason": {
            "type": "string",
            "description": "Short reason, e.g. 'user asked me to keep watch'.",
        }
    },
    "required": [],
}


def _default_guard_signal(reason: str) -> bool:
    from ..core import live_contracts

    log.info("enter_guard: writing guardian enter_guard verb (reason=%s)", reason)
    return live_contracts.write_guardian_request(live_contracts.VERB_ENTER_GUARD)


class EnterGuardTool:
    """Conv-compatible tool: ask the guardian to enter Guard mode."""

    name = GUARD_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(
        self,
        guard_signal: Callable[[str], bool] = _default_guard_signal,
    ) -> None:
        self._guard_signal = guard_signal

    def spec(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        reason = str(kwargs.get("reason") or "model requested guard")
        try:
            ok = self._guard_signal(reason)
        except Exception:
            log.exception("enter_guard: signal raised")
            return {"status": "error", "detail": "could not signal guard"}
        if ok:
            return {
                "status": "guarding",
                "detail": "Entering guard mode — I'll keep watch.",
            }
        return {"status": "error", "detail": "guard request was not accepted"}


def install_enter_guard_tool(tool: EnterGuardTool | None = None):
    """Add ``enter_guard`` to conv's registry for this session."""
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug(
            "conv core_tools not importable — enter_guard install skipped",
            exc_info=True,
        )
        return None
    try:
        tool = tool or EnterGuardTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, GUARD_TOOL_NAME: tool}
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != GUARD_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv enter_guard tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("enter_guard install failed (non-fatal)")
        return None


def remove_enter_guard_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv enter_guard tool")
    except Exception:
        log.debug("enter_guard remove failed (non-fatal)", exc_info=True)
