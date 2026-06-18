"""M30 — home_assistant_get_states tool.

Returns the current entity states from HA. Optionally filters by an
`entity_filter` prefix (e.g. "light." to get only lights).

Auth uses HA_URL + HA_TOKEN from env. Never opens ReachyMini.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.integrations.ha_client import ha_get

logger = logging.getLogger(__name__)


class HomeAssistantGetStates(Tool):
    name = "home_assistant_get_states"
    description = (
        "Get the current state of Home Assistant entities. Optionally filter by "
        "an entity_id prefix (e.g. 'light.' for only lights, 'switch.' for switches). "
        "Returns a list of {entity_id, state, attributes} objects. "
        "Prefer `home_assistant_find_entity` first to discover entity_ids from "
        "natural-language descriptions instead of guessing them."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "entity_filter": {
                "type": "string",
                "description": "Optional entity_id prefix to filter (e.g. 'light.', 'sensor.temperature_').",
            },
        },
        "required": [],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        result = ha_get("/api/states")
        if not result.get("ok"):
            return result

        entities = result.get("data") or []
        if not isinstance(entities, list):
            return {"ok": False, "error": "unexpected response shape from HA"}

        entity_filter = (kwargs.get("entity_filter") or "").strip()
        if entity_filter:
            entities = [e for e in entities if e.get("entity_id", "").startswith(entity_filter)]

        return {"ok": True, "count": len(entities), "entities": entities}
