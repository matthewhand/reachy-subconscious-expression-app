"""Tool: sleep — signal the guardian to enter SLEEPING state.

For M5 this is a stub: writes a sentinel desire with intent='calm' to the queue
so the subconscious-aware downstream knows the conscious thread asked to end.
M8 replaces it with a real signal to the guardian thread.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.tool_helpers import build_desire, get_queue

logger = logging.getLogger(__name__)


class SleepTool(Tool):
    name = "sleep"
    description = (
        "Tell the robot to go to sleep. The conscious thread closes; the body "
        "returns to neutral and motors de-energize. Wake the robot by saying a "
        "wake-word. Returns immediately; you do NOT have time to say anything "
        "else after calling this."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "reason": {
                "type": "string",
                "description": "Short reason for the sleep request (logged).",
                "default": "user-requested",
            },
        },
        "required": [],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        reason = kwargs.get("reason", "user-requested")
        logger.info("sleep tool called: reason=%r", reason)
        try:
            desire = build_desire(
                source="tool_call",
                intent="calm",
                prosody="calm",
                intensity=0.0,
                duration_hint_s=0.5,
                last_user_utterance=f"[sleep requested: {reason}]",
            )
            get_queue().enqueue(desire)
        except Exception as e:
            logger.exception("sleep enqueue failed")
            return {"sleeping": False, "error": str(e)}
        # In M8, this will signal the guardian's sleep_event and the conscious
        # thread will close gracefully. For M5 we just acknowledge.
        return {
            "sleeping": True,
            "message": f"Going to sleep. Wake me by saying 'okay nabu'. ({reason})",
        }
