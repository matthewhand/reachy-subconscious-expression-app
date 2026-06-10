"""Settings — Behaviour section (the `/settings` page).

The Settings area owns all configuration: `/settings` itself renders the
Behaviour section (every registry-driven toggle plus the quiet-mode /
notification-LLM controls), and the other sections (backends, voice,
personas, …) keep their existing routes, rendered under the Settings tab
with the ``SETTINGS_NAV`` sub-navigation (see ``server.py`` / ``base.html``).
The old Behaviours tab redirects here.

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
