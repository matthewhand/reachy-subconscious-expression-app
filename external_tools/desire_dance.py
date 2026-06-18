"""Tool: desire_dance — explicit dance by name. Validated server-side."""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.core.tool_helpers import build_desire, get_queue, get_registry

logger = logging.getLogger(__name__)


class DesireDance(Tool):
    name = "desire_dance"
    description = (
        "Queue a specific dance by name. Call list_dances() first if you need "
        "to see what's available. Returns immediately; do NOT wait."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Dance primitive name."},
            "intensity": {
                "type": "number", "minimum": 0.0, "maximum": 1.0, "default": 0.5,
            },
        },
        "required": ["name"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        name = kwargs.get("name", "").strip()
        if not name:
            return {"queued": False, "error": "name required"}

        registry = get_registry()
        if not registry.validate_name("dance", name):
            samples = list(registry.dances())[:5]
            return {
                "queued": False,
                "error": f"unknown dance {name!r}",
                "suggest": "call list_dances() to see available dances",
                "sample": samples,
            }

        try:
            desire = build_desire(
                source="tool_call",
                intent="amused",  # dance defaults to amused intent; subconscious uses primitives list
                primitives=[name],
                intensity=float(kwargs.get("intensity", 0.5)),
            )
        except Exception as e:
            logger.exception("desire_dance: failed to build desire")
            return {"queued": False, "error": str(e)}
        return get_queue().enqueue(desire)
