"""Settings — Core hub (the `/settings` page).

The Settings area owns all configuration: `/settings` is the Core hub —
five domain accordions (audio, vision, behaviour, integrations, display)
with registry-driven toggles plus bespoke panels (quiet mode, night volume,
power, vision LLM). Other sections (backends, voice, personas, …) keep
their existing routes, rendered under Settings with the ``SETTINGS_NAV``
sub-navigation (see ``server.py`` / ``base.html``). The old Behaviours tab
redirects here.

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
        and links to the existing config tabs).

        M99 — also carries the guard vision deep-pass status so its config panel
        pre-populates. ``status()`` NEVER includes the key value (only set/length
        /last-4), so this FAMILY-tier GET cannot leak the secret (the save route
        below stays ADMIN, matching /credentials/set)."""
        from reachy_subconscious_expression_app.core.credentials import DEFAULT_ENV_FILE
        from reachy_subconscious_expression_app.guard.vision_llm import VisionLLMClient
        return _render(request, "settings",
                       vision_llm=VisionLLMClient().status(),
                       env_path=str(DEFAULT_ENV_FILE))
