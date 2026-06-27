"""Glance tab — a stripped-down at-a-glance view.

For when the full dashboard is more than you need: just the current mode
(asleep / idle / in conversation / on guard) and the last few diary entries.
Render-only — it reuses the existing ``/state``, ``/guard/status`` and
``/diary/data`` endpoints client-side, so there is no new data plumbing here.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse


def register(app) -> None:
    from .. import server as S

    @app.get("/glance", response_class=HTMLResponse, tags=["webui"])
    async def glance(request: Request) -> HTMLResponse:
        return S._render(request, "glance")
