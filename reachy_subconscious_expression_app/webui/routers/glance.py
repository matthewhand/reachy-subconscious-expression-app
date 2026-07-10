"""Operating Mode tab (URL ``/glance``) — Sleep / Active / Guard / Puppet.

Four modes share one specifics panel. Puppet embeds the former Express
picker (catalog still served via ``express_page.catalog_snapshot``).
"""

from __future__ import annotations

import json

from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, Response

from ...core.ephemeral_paths import path_for

_VALID_MODES = frozenset({"sleep", "active", "guard", "puppet"})


def resolve_live_mode() -> str:
    """Map guardian lifecycle → Operating Mode pad: sleep | active | guard.

    Puppet is operator-only (never inferred from live state).
    """
    try:
        from ...core import live_contracts
        gs = live_contracts.read_guardian_state() or {}
        if gs.get("guard_mode_engaged"):
            return "guard"
        st = str(gs.get("state") or "").upper()
        if st == "SLEEPING":
            return "sleep"
    except Exception:
        pass
    return "active"


def register(app) -> None:
    from .. import server as S
    from .express_page import catalog_snapshot

    @app.get("/glance", response_class=HTMLResponse, tags=["webui"])
    async def glance(request: Request) -> HTMLResponse:
        # Explicit ?mode= wins (deep links from /motors, /express, /guard).
        # Otherwise open on the robot's current lifecycle mode.
        raw = (request.query_params.get("mode") or "").strip().lower()
        if raw in _VALID_MODES:
            mode = raw
            mode_pinned = True
        else:
            mode = resolve_live_mode()
            mode_pinned = False
        cat = catalog_snapshot()
        return S._render(
            request, "glance",
            catalog=cat,
            initial_mode=mode,
            mode_pinned=mode_pinned,
        )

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
