"""Root landing redirect (``GET /``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). PUBLIC: the root redirect must always work (no token) so
a browser bookmark survives even when REACHY_TOKEN is unset.
"""

from __future__ import annotations

import os

from fastapi import Request
from fastapi.responses import HTMLResponse

from ..redirects import redirect_preserving_query


def register(app) -> None:
    @app.get("/", response_class=HTMLResponse, tags=["webui"])
    async def root(request: Request) -> HTMLResponse:
        # PUBLIC — root redirect must always work (no token) so a browser
        # bookmark survives even when REACHY_TOKEN is unset. Preserve ?token=
        # when present so enforce+LAN bookmarks keep working after redirect.
        # Explicit mode bookmarks continue to select the classic panel.
        companion = os.getenv("REACHY_WEBUI_HOME") == "companion"
        home = "/companion" if companion and "mode" not in request.query_params else "/glance"
        return redirect_preserving_query(request, home)
