"""M30 — home_assistant_render_template tool.

Renders a Home Assistant Jinja template via the /api/template endpoint.
Lets the LLM ask questions like "how many lights are on" via a one-line
Jinja expression evaluated server-side.

Auth uses HA_URL + HA_TOKEN from env. Never opens ReachyMini.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.integrations.ha_client import ha_post

logger = logging.getLogger(__name__)


class HomeAssistantRenderTemplate(Tool):
    name = "home_assistant_render_template"
    description = (
        "Render a Home Assistant Jinja template against the live HA state. "
        "Useful for aggregate queries like counting lights, picking the warmest "
        "room, summarising states. Example template: "
        "\"{{ states.light | selectattr('state', 'eq', 'on') | list | count }}\". "
        "Returns the rendered string."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "template": {
                "type": "string",
                "description": "Jinja template string evaluated against HA state.",
            },
        },
        "required": ["template"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        template = (kwargs.get("template") or "").strip()
        if not template:
            return {"ok": False, "error": "template is required"}

        result = ha_post("/api/template", body={"template": template})
        if not result.get("ok"):
            return result
        return {"ok": True, "rendered": str(result.get("data") or "")}
