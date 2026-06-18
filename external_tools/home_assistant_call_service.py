"""M30 — home_assistant_call_service tool.

Calls a Home Assistant service. Most-used pattern is `light.turn_on`,
`switch.toggle`, etc.

Auth uses HA_URL + HA_TOKEN from env. Never opens ReachyMini.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.integrations.ha_client import ha_post

logger = logging.getLogger(__name__)


class HomeAssistantCallService(Tool):
    name = "home_assistant_call_service"
    description = (
        "Call a Home Assistant service. Pattern: domain.service(entity_id, ...service_data). "
        "Examples: domain='light' service='turn_on' entity_id='light.kitchen' with "
        "service_data={'brightness': 200}. Returns the list of state changes. "
        "Prefer `home_assistant_find_entity` first to discover entity_ids from "
        "natural-language descriptions instead of guessing them."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "domain": {
                "type": "string",
                "description": "Service domain (e.g. 'light', 'switch', 'media_player', 'notify').",
            },
            "service": {
                "type": "string",
                "description": "Service name within the domain (e.g. 'turn_on', 'toggle', 'volume_set').",
            },
            "entity_id": {
                "type": "string",
                "description": "Optional target entity_id. Most services need one; some (like 'notify.*') don't.",
            },
            "service_data": {
                "type": "object",
                "description": "Optional extra arguments (e.g. {'brightness': 200, 'color_name': 'blue'}).",
            },
        },
        "required": ["domain", "service"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        domain = (kwargs.get("domain") or "").strip()
        service = (kwargs.get("service") or "").strip()
        if not domain:
            return {"ok": False, "error": "domain is required"}
        if not service:
            return {"ok": False, "error": "service is required"}

        body: Dict[str, Any] = {}
        entity_id = (kwargs.get("entity_id") or "").strip()
        if entity_id:
            body["entity_id"] = entity_id
        extra = kwargs.get("service_data") or {}
        if isinstance(extra, dict):
            body.update(extra)

        path = f"/api/services/{domain}/{service}"
        return ha_post(path, body=body)
