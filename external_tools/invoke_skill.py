"""M14.1 — invoke_skill tool.

Returns the full markdown body of a named skill so the LLM can read +
follow its instructions inline. Skills are prompts, not executable code.

On success: `{ok: true, name, body}`.
On unknown name: `{ok: false, error, available}` so the LLM can recover
by picking a real skill from the hint list.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.identity.skills_registry import SkillRegistry

logger = logging.getLogger(__name__)


class InvokeSkill(Tool):
    name = "invoke_skill"
    description = (
        "Read the full markdown body of a named skill. The body contains "
        "instructions the LLM should read + follow inline. Call list_skills() "
        "first to see available names. Returns {ok, name, body} on success "
        "or {ok: false, error, available} if the name doesn't exist."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "The skill name (e.g. 'announce_milestone'). Must match a name from list_skills().",
            },
        },
        "required": ["name"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        name = (kwargs.get("name") or "").strip()
        if not name:
            return {"ok": False, "error": "name is required"}
        try:
            reg = SkillRegistry()
            body = reg.body_for_llm(name)
        except Exception as e:
            logger.exception("invoke_skill failed")
            return {"ok": False, "error": str(e)}
        if body is None:
            available = [row["name"] for row in reg.list_for_llm()]
            return {
                "ok": False,
                "error": f"unknown skill {name!r}; call list_skills() to see the available names",
                "available": available,
            }
        return {"ok": True, "name": name, "body": body}
