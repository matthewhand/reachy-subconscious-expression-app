"""LLM-backend health surface — ``GET /llm/health``.

Read-only view of which analysis backend is configured and how its features
(notification classify / interpret / batch, the M78 expression selector) are
faring on their most recent calls, so a silently-degraded LLM is visible on the
dashboard instead of only in the journal. Backed by
``reachy_subconscious_expression_app.llm.health.snapshot()``; the outcomes it
reads are recorded by the call sites themselves.
"""

from __future__ import annotations


def register(app) -> None:
    from ...llm import health as _llm_health
    from .. import server as S

    @app.get("/llm/health", tags=["llm"], dependencies=S._FAMILY)
    async def llm_health() -> dict:
        """Overall + per-feature LLM health. Never 500s — a read failure
        degrades to an ``unknown`` snapshot."""
        try:
            return _llm_health.snapshot()
        except Exception:  # noqa: BLE001 — health view must not break the page
            return {"overall": "unknown", "configured": False,
                    "backend": "none", "base_url": None, "model": "",
                    "features": []}
