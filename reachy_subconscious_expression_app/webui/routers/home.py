"""Root landing redirect (``GET /``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). PUBLIC: the root redirect must always work (no token) so
a browser bookmark survives even when REACHY_TOKEN is unset.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, RedirectResponse


def register(app) -> None:
    @app.get("/", response_class=HTMLResponse, tags=["webui"])
    async def root(request: Request) -> HTMLResponse:
        # PUBLIC — root redirect must always work (no token) so a browser
        # bookmark survives even when REACHY_TOKEN is unset.
        return RedirectResponse(url="/overview", status_code=307)
