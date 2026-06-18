"""Tool: list_emotions — return the live emotion catalog."""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.core.tool_helpers import get_registry

logger = logging.getLogger(__name__)


class ListEmotions(Tool):
    name = "list_emotions"
    description = (
        "Return the available emotion primitives as a JSON array of {name, description}. "
        "Call this before desire_emotion(name) if you need to pick one specifically."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        try:
            emotions = get_registry().list_emotions_payload()
        except Exception as e:
            logger.exception("list_emotions failed")
            return {"error": str(e), "emotions": []}
        return {"emotions": emotions, "count": len(emotions)}
