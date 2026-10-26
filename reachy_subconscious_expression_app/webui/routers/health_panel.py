"""Issue #205: ``/health/panel`` card + ``/health/panel.json`` (family tier, GET only)."""
from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse


def _guardian_view(S) -> dict:
    from reachy_subconscious_expression_app.core import live_contracts
    out = dict(S._state_guardian())
    raw = live_contracts.read_guardian_state() or {}
    if out.get("online"):
        for key in ("since_ts", "statue", "motor_estop"):
            out[key] = raw.get(key)
    return out


def register(app) -> None:
    from .. import server as S
    from .. import health_panel as H
    from reachy_subconscious_expression_app.core import obs_status

    _FAMILY = S._FAMILY

    @app.get("/health/panel", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def health_panel_page(request: Request) -> HTMLResponse:
        """Compact Health card: guardian, Pipecat session, last 5 turns,
        audio health, robot load. Polls the JSON every 2 s while visible."""
        return S.TEMPLATES.TemplateResponse(request, "health_panel.html", {})

    @app.get("/health/panel.json", tags=["state"], dependencies=_FAMILY)
    def health_panel_json() -> JSONResponse:
        """Read-only snapshot. Computed per request; nothing runs between polls."""
        return JSONResponse(H.collect(
            lambda: _guardian_view(S), S._state_subconscious,
            S._state_ambient_noise, obs_status.read_snapshot))
