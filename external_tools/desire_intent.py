"""Tool: desire_intent — preferred high-level expression channel.

LLM names an *intent category* (acknowledge / amused / curious / …) and the
subconscious chooses the concrete primitive. Fire-and-forget: enqueues a
MotionDesire and returns immediately.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.core.tool_helpers import build_desire, get_queue

logger = logging.getLogger(__name__)

VALID_INTENTS = [
    "acknowledge", "answer", "greet", "decline", "clarify",
    "alert", "amused", "curious", "calm",
]
VALID_PROSODIES = ["calm", "energetic", "terse", "warm", "serious"]


class DesireIntent(Tool):
    """Signal an emotional/expressive intent. Subconscious picks the motion."""

    name = "desire_intent"
    description = (
        "Express how you feel right now. The body chooses the motion. "
        "Returns immediately; do NOT wait. Prefer this over desire_dance/desire_emotion "
        "when you don't have a specific named gesture in mind."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": VALID_INTENTS,
                "description": "What the gesture should communicate.",
            },
            "prosody": {
                "type": "string",
                "enum": VALID_PROSODIES,
                "default": "calm",
                "description": "How the gesture should feel (energetic vs terse etc).",
            },
            "intensity": {
                "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5,
            },
            "duration_hint_s": {
                "type": "number", "minimum": 0.0, "maximum": 6.0, "default": 2.0,
            },
            "interruptible": {"type": "boolean", "default": True},
        },
        "required": ["intent"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        try:
            desire = build_desire(
                source="tool_call",
                intent=kwargs["intent"],
                prosody=kwargs.get("prosody", "calm"),
                intensity=float(kwargs.get("intensity", 0.5)),
                duration_hint_s=float(kwargs.get("duration_hint_s", 2.0)),
                interruptible=bool(kwargs.get("interruptible", True)),
            )
        except Exception as e:
            logger.exception("desire_intent: failed to build desire")
            return {"queued": False, "error": str(e)}
        return get_queue().enqueue(desire)
