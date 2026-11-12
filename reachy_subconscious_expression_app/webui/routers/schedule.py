"""Daily schedule page — promoted from experimental lab/rhythm.

Opened from the topbar calendar icon and the Modes rail Schedule card.
The editor is the same 24-hour timeline; Apply writes ``POST /night_volume``.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/schedule", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def schedule(request: Request) -> HTMLResponse:
        """Daily sleep/quiet/guard timeline (topbar calendar icon)."""
        return _render(request, "schedule", page_label="Schedule")
