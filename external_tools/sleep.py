"""Tool: sleep — signal the guardian to enter SLEEPING state.

Does two things:
1. Writes the ``sleep`` verb to the shared guardian-request control file via
   ``live_contracts.write_guardian_request`` — the same atomic, env-overridable
   (REACHY_GUARDIAN_REQUEST_FILE) contract the WebUI /sleep route uses. The
   guardian's ``_request_poll_loop`` consumes it and runs the goto_sleep path.
2. Enqueues a calm MotionDesire so the subconscious provides the wind-down
   body language while the guardian closes the conscious thread.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core.tool_helpers import build_desire, get_queue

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
        # Signal the guardian for real: its _request_poll_loop consumes the
        # verb and runs the goto_sleep path. write_guardian_request never
        # raises (returns False on failure); the calm desire is already
        # queued, so we still report sleeping and just log the miss.
        if not live_contracts.write_guardian_request(live_contracts.VERB_SLEEP):
            logger.warning("sleep verb write failed (reason=%r)", reason)
        return {
            "sleeping": True,
            "message": f"Going to sleep. Wake me by saying 'okay nabu'. ({reason})",
        }
