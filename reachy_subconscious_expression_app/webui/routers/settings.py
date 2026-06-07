"""Settings landing page — one place for all configuration.

First cut (non-destructive): a dedicated ``/settings`` page that surfaces the
registry-driven quick toggles (the same ones the Behaviours tab shows) and a
grouped index of links to every detailed configuration tab. The existing
per-area tabs (backends, voice, personas, …) are left in place and keep
working; this page is the consolidated entry point the operator asked for so
the front page can stay focused on operational modes.

M53 ``register(app)`` pattern: shared ``_render``/``_FAMILY`` are captured from
the live ``server`` module inside ``register``.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/settings", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def settings(request: Request) -> HTMLResponse:
        """Render the consolidated Settings page (render-only; data via /config
        and links to the existing config tabs)."""
        return _render(request, "settings")
