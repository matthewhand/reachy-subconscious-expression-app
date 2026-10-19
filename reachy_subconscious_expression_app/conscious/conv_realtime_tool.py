"""Voice arm for the OpenAI Realtime test (issue #71).

A local (free) conversation gets one extra tool, ``arm_openai_voice_test``.
The user says something like "arm the OpenAI voice test". The tool sets
the one-shot realtime arm and asks the guardian to sleep (plain, unlocked).
The next "hey mycroft" then opens ONE guarded OpenAI Realtime session
(gpt-realtime-mini, at most 60 s).

The tool is installed only while the cost guard is enabled. It never talks
to OpenAI itself. Same registry seam as ``conv_sleep_tool``.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict

log = logging.getLogger("conscious.conv_realtime")

TOOL_NAME = "arm_openai_voice_test"

_DESCRIPTION = (
    "Arm ONE short paid OpenAI Realtime voice test. Call this ONLY when the "
    "user explicitly asks to arm or start the OpenAI voice test (for example "
    "'arm the OpenAI voice test'). The robot then goes to sleep; the user says "
    "'hey mycroft' within two minutes to start one session of at most 60 "
    "seconds. Tell the user exactly that. Never call this on your own."
)


def _default_sleep(reason: str) -> bool:
    from ..core import live_contracts
    return live_contracts.write_guardian_request(live_contracts.VERB_SLEEP, arg="plain")


class ArmRealtimeTestTool:
    name = TOOL_NAME
    description = _DESCRIPTION
    parameters_schema: Dict[str, Any] = {"type": "object", "properties": {}, "required": []}

    def __init__(self, sleep_signal: Callable[[str], bool] = _default_sleep) -> None:
        self._sleep = sleep_signal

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
        try:
            self._sleep("arm_openai_voice_test")
        except Exception:
            log.exception("arm tool: sleep request failed")
        return {"status": "armed",
                "detail": ("Armed. I'll go to sleep now. Say 'hey mycroft' within two "
                           "minutes for one OpenAI test of at most 60 seconds.")}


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
