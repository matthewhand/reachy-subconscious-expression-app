"""Tool: list_dances — return the live dance catalog."""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.core.tool_helpers import get_registry

logger = logging.getLogger(__name__)


class ListDances(Tool):
    name = "list_dances"
    description = (
        "Return the available dance primitives as a JSON array of {name, description}. "
        "Call this before desire_dance(name) if you need to pick one specifically."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        try:
            dances = get_registry().list_dances_payload()
        except Exception as e:
            logger.exception("list_dances failed")
            return {"error": str(e), "dances": []}
        return {"dances": dances, "count": len(dances)}
