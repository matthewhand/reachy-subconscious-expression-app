"""Glance tab — a stripped-down at-a-glance view.

For when the full dashboard is more than you need: just the current mode
(asleep / idle / in conversation / on guard) and the last few diary entries.
Render-only — it reuses the existing ``/state``, ``/guard/status`` and
``/diary/data`` endpoints client-side, so there is no new data plumbing here.

Added: active last detection serving for image+vector component (person yaw / face pitch).
"""

from __future__ import annotations

import json

from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ...core.ephemeral_paths import path_for


def register(app) -> None:
    from .. import server as S

    @app.get("/glance", response_class=HTMLResponse, tags=["webui"])
    async def glance(request: Request) -> HTMLResponse:
        return S._render(request, "glance")

    @app.get("/active/last_detection", tags=["webui"])
    async def active_last_detection_meta() -> JSONResponse:
        """Metadata for last active person/face detection: deltas + flags + image url.
        Returns 404-style present:false when no data (UI hides component).
        """
        p = path_for("active_last_detection_json")
        if not p.exists():
            return JSONResponse({"present": False})
        try:
            d = json.loads(p.read_text())
            d["present"] = True
            jpg_p = path_for("active_last_detection_jpg")
            if jpg_p.exists():
                d.setdefault("image_url", "/active/last_detection.jpg")
            # else: no image_url, UI should not render <img> or handle 404
            return JSONResponse(d)
        except Exception:
            return JSONResponse({"present": False})

    @app.get("/active/last_detection.jpg", tags=["webui"])
    async def active_last_detection_image() -> Response:
        """Raw jpeg of the last relevant active detection image (person+face)."""
        p = path_for("active_last_detection_jpg")
        if not p.exists():
            raise HTTPException(status_code=404, detail="no active detection image")
        return Response(p.read_bytes(), media_type="image/jpeg")
