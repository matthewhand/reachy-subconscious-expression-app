"""M14.1 — list_skills tool.

Returns the catalog of markdown skills (Claude-Code-style) bundled with
the app. Each entry is `{name, description, when_to_use?}`. The LLM uses
this to decide which skill to invoke via `invoke_skill(name)`.

Skills are prompts the LLM reads + follows; they do NOT execute code on
our side. See `reachy_subconscious_expression_app.skills_registry` for
the underlying registry implementation.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.identity.skills_registry import SkillRegistry

logger = logging.getLogger(__name__)


class ListSkills(Tool):
    name = "list_skills"
    description = (
        "List the markdown skills bundled with this app. Returns a JSON array "
        "of {name, description, when_to_use?}. Call this first to discover "
        "available skills, then invoke_skill(name) to read the full instructions."
    )
    parameters_schema = {"type": "object", "properties": {}, "required": []}

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        try:
            skills = SkillRegistry().list_for_llm()
        except Exception as e:
            logger.exception("list_skills failed")
            return {"ok": False, "error": str(e), "skills": []}
        return {"ok": True, "count": len(skills), "skills": skills}
