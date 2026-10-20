"""Voice start for the OpenAI Realtime test (follow-up to issue #71).

A local (free) conversation gets one extra tool, ``arm_openai_voice_test``.
The user says something like "start the OpenAI test". The tool sets the
one-shot realtime arm, marks a chat handoff, and asks the guardian to
restart conversation *in place*. The same session's successor is ONE
guarded OpenAI Realtime session (gpt-realtime-mini, at most 60 s).

No sleep and no second wake word. When that guarded session ends, the
existing end-callback still puts the robot to sleep.

The button/arm path is unchanged: arm, then ``hey mycroft`` (that model
uses normal sensitivity while the arm is live).

The tool is installed only while the cost guard is enabled. It never talks
to OpenAI itself. Same registry seam as ``conv_sleep_tool``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

log = logging.getLogger("conscious.conv_realtime")

TOOL_NAME = "arm_openai_voice_test"

# Phrases the local chat is told to treat as "start the guarded test now".
# "okay nabu" is the wake word that opened this local chat; these are what
# the user says *after* that (or in the same utterance).
START_PHRASES = (
    "start the OpenAI test",
    "start the OpenAI voice test",
    "arm the OpenAI voice test",
    "begin the OpenAI realtime test",
    "start the realtime test",
)

_PHRASE_LIST = ", ".join(repr(p) for p in START_PHRASES)

_DESCRIPTION = (
    "Start ONE short paid OpenAI Realtime voice test right now. Call this "
    "ONLY when the user explicitly asks to start or arm the OpenAI / "
    "realtime voice test (for example " + _PHRASE_LIST + "). The current "
    "local chat hands off into one session of at most 60 seconds. Do NOT "
    "ask the user for another wake word. Do not sleep the robot first. Never "
    "call this on your own."
)


def _default_handoff() -> bool:
    from ..core import live_contracts
    return live_contracts.write_guardian_request(
        live_contracts.VERB_HANDOFF_REALTIME)


class ArmRealtimeTestTool:
    name = TOOL_NAME
    description = _DESCRIPTION
    parameters_schema: Dict[str, Any] = {"type": "object", "properties": {}, "required": []}

    def __init__(self, handoff_signal: Callable[[], bool] = _default_handoff,
                 sleep_signal: Callable[..., bool] | None = None) -> None:
        # sleep_signal is accepted for older call sites / tests; ignored.
        self._handoff = handoff_signal

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name,
                "description": self.description, "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        from ..conversation import realtime_guard as rg
        locked, estopped = rg.lock_state()
        why = rg.can_arm(locked=locked, estopped=estopped)
        if why:
            return {"status": "refused", "reason": why,
                    "detail": f"The OpenAI voice test can't be armed right now ({why})."}
        rg.arm(source="voice")
        rg.request_handoff()
        try:
            self._handoff()
        except Exception:
            log.exception("arm tool: handoff request failed")
        return {"status": "starting",
                "detail": ("Starting one OpenAI test of at most 60 seconds now.")}


def install_realtime_arm_tool(tool: ArmRealtimeTestTool | None = None):
    """Add the tool for this session. Returns ``None`` (nothing installed)
    when the guard is disabled or conv's registry isn't importable."""
    try:
        from ..conversation import realtime_guard as rg
        if not rg.GuardConfig.from_env().enabled:
            return None
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("realtime arm tool install skipped", exc_info=True)
        return None
    try:
        tool = tool or ArmRealtimeTestTool()
        saved = (dict(core.ALL_TOOLS), list(core.ALL_TOOL_SPECS))
        core.ALL_TOOLS = {**core.ALL_TOOLS, TOOL_NAME: tool}
        core.ALL_TOOL_SPECS = [s for s in core.ALL_TOOL_SPECS if s.get("name") != TOOL_NAME] + [tool.spec()]
        log.info("installed conv %s tool", TOOL_NAME)
        return saved
    except Exception:
        log.exception("realtime arm tool install failed (non-fatal)")
        return None


def remove_realtime_arm_tool(token) -> None:
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = token
    except Exception:
        log.debug("realtime arm tool remove failed (non-fatal)", exc_info=True)
