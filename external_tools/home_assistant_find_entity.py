"""M32 — home_assistant_find_entity tool.

BM25 semantic search over HA entity names. The LLM uses this when it
needs to resolve a fuzzy reference like "kitchen light" to a real
entity_id like `light.kitchen_ceiling_main` before calling
home_assistant_call_service.

Backed by `entity_search.search_entities` — fetches the live HA entity
list (once per minute, cached) and runs Haystack BM25 over entity_id +
friendly_name. No embedding model needed.
"""

from __future__ import annotations

import logging
from typing import Any, Dict

from reachy_mini_conversation_app.tools.core_tools import Tool, ToolDependencies

from reachy_subconscious_expression_app.llm.entity_search import search_entities

logger = logging.getLogger(__name__)


class HomeAssistantFindEntity(Tool):
    name = "home_assistant_find_entity"
    description = (
        "Fuzzy-search Home Assistant entities by name or description. "
        "Returns the top matches with entity_id, friendly_name, current state, "
        "and a BM25 relevance score. Use this BEFORE home_assistant_call_service "
        "when you have a natural-language reference like 'kitchen light' but "
        "don't know the exact entity_id. Optionally constrain to a domain "
        "(e.g. 'light', 'switch', 'sensor')."
    )
    parameters_schema = {
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "Natural-language entity description (e.g. 'kitchen light', 'living room speaker').",
            },
            "domain": {
                "type": "string",
                "description": "Optional domain filter (e.g. 'light', 'switch', 'sensor', 'media_player').",
            },
            "top_k": {
                "type": "integer",
                "description": "Max number of matches to return. Default 5.",
            },
        },
        "required": ["query"],
    }

    async def __call__(self, deps: ToolDependencies, **kwargs: Any) -> Dict[str, Any]:
        query = (kwargs.get("query") or "").strip()
        if not query:
            return {"ok": False, "error": "query is required",
                    "hint": "pass query='kitchen light' or similar"}
        domain = kwargs.get("domain")
        top_k = int(kwargs.get("top_k") or 5)
        try:
            hits = search_entities(query, top_k=top_k, domain=domain)
        except Exception as e:
            logger.exception("entity search failed")
            return {"ok": False, "error": f"search failed: {e}",
                    "hint": "verify HA_URL + HA_TOKEN env vars are reachable"}
        return {
            "ok": True,
            "query": query,
            "matches": [
                {
                    "entity_id": h.entity_id,
                    "friendly_name": h.friendly_name,
                    "state": h.state,
                    "score": round(h.score, 3),
                }
                for h in hits
            ],
            "count": len(hits),
        }
