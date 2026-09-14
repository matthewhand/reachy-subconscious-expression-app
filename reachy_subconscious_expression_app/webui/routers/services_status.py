"""Connected services status page — displays last attempt status and time since."""
from __future__ import annotations

import asyncio
from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse

from .. import server as S
from ...core.service_tracker import ServiceTracker


def register(app) -> None:
    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/status", response_class=HTMLResponse, tags=["webui"], dependencies=_FAMILY)
    @app.get("/services", response_class=HTMLResponse, tags=["webui"], dependencies=_FAMILY)
    async def services_status_page(request: Request) -> HTMLResponse:
        """HTML status dashboard showing connected services, attempt status, and time since."""
        tracker = ServiceTracker.get()
        summary = tracker.get_summary()
        return _render(
            request,
            "services_status",
            summary=summary,
            page="status",
        )

    @app.get("/api/status", tags=["webui"], dependencies=_FAMILY)
    @app.get("/api/services", tags=["webui"], dependencies=_FAMILY)
    async def api_status() -> JSONResponse:
        """JSON summary of all connected services and power/battery status."""
        tracker = ServiceTracker.get()
        return JSONResponse(tracker.get_summary())

    @app.post("/api/status/probe", tags=["webui"], dependencies=_FAMILY)
    async def api_probe_all() -> JSONResponse:
        """Trigger parallel connectivity probes across all connected services."""
        tracker = ServiceTracker.get()
        await tracker.probe_all()
        return JSONResponse(tracker.get_summary())

    @app.post("/api/status/probe/{service_id}", tags=["webui"], dependencies=_FAMILY)
    async def api_probe_single(service_id: str) -> JSONResponse:
        """Trigger connectivity probe for a single service."""
        tracker = ServiceTracker.get()
        try:
            res = await tracker.probe(service_id)
            return JSONResponse({"ok": True, "service": res.__dict__})
        except KeyError:
            return JSONResponse({"ok": False, "error": f"Unknown service: {service_id}"}, status_code=404)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)
