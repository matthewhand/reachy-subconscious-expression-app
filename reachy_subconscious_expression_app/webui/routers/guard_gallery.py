"""Guard-mode gallery routes (``/guard/gallery``, ``/guard/gallery/image/{id}``,
``/guard/latest_capture``).

The durable companion to the live ``/guard/stream``: where the stream only ever
holds the single latest frame, the gallery lets the operator **scrub back
through every frame the patrol saved** (each tagged with the look-position it
was shot from, the time, and any detections).

The frames live in the tmpfs guard gallery written by the guardian
(``guard.gallery.GuardGallery``); this router is the read side and runs in the
WebUI sidecar process, so it constructs its own ``GuardGallery`` pointing at the
same env-resolved directory.

PRIVACY: unlike ``/guard/stream`` (refused unless guard mode is *currently*
engaged), the gallery is a historical record meant to be reviewed AFTER a
patrol, so it is NOT gated on the live guard flag — it sits behind the same
FAMILY auth tier as the rest of the operator dashboard. The image route is
path-traversal-safe (the id is validated in ``GuardGallery.read_image``).

M53 register() pattern — mirrors ``guard_stream.py``: the handlers reference the
live ``server`` module captured in ``register(app)`` for the shared auth tier +
error model.
"""

from __future__ import annotations

from fastapi import Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from ...guard.gallery import GuardGallery


class _PinBody(BaseModel):
    """Pin/unpin one gallery frame. ``pinned`` defaults to True (the common
    case — a one-click "keep this"); pass ``pinned=false`` to release it."""

    eid: str
    pinned: bool = True


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    @app.get("/guard/gallery", tags=["control"], dependencies=_FAMILY)
    async def guard_gallery(offset: int = 0, limit: int = 60,
                            show_unconfirmed: int = 0) -> JSONResponse:
        """List saved guard frames, newest first, PAGINATED.

        Returns ``{count, offset, limit, entries:[{id, ts, session, body_yaw,
        head_hint, detections, consensus?, _yolo?}]}`` where ``count`` is the
        TOTAL number of frames and ``entries`` is one page (≤ ``limit``). Paging
        keeps the WebUI from rendering the whole RAM gallery into the DOM at
        once. ``limit`` is clamped to 1..200.

        M99 — frames the deep pass DISPUTED (the LLM denied the detector) are
        HIDDEN unless ``show_unconfirmed=1``; verified / preliminary / pre-M99
        frames always show. Best-effort: a missing/empty gallery reads back as
        an empty list (200), never an error."""
        offset = max(0, offset)
        limit = max(1, min(limit, 200))
        g = GuardGallery()
        entries = g.list_entries(offset=offset, limit=limit,
                                 show_unconfirmed=bool(show_unconfirmed))
        return JSONResponse({"count": g.count(), "offset": offset,
                             "limit": limit, "entries": entries})

    @app.post("/guard/gallery/pin", tags=["control"], dependencies=_FAMILY,
              responses={404: {"model": ErrorResponse,
                              "description": "No gallery frame with that id."}})
    async def guard_gallery_pin(body: _PinBody) -> JSONResponse:
        """M100 — PIN (or unpin) a gallery frame so retention never auto-deletes
        it. Pinned frames are exempt from EVERY prune pass (age, disk, count).

        Body: ``{eid, pinned?}`` — ``pinned`` defaults to True. Returns
        ``{ok, id, pinned}`` on success; 404 if the id is malformed or no frame
        has it (the pin/unpin is a best-effort sidecar patch). FAMILY tier, same
        as the rest of the gallery."""
        g = GuardGallery()
        ok = g.pin(body.eid) if body.pinned else g.unpin(body.eid)
        if not ok:
            return JSONResponse(
                {"ok": False, "error": "gallery frame not found"},
                status_code=404)
        return JSONResponse({"ok": True, "id": body.eid, "pinned": body.pinned})

    @app.get("/guard/gallery/image/{eid}", tags=["control"], dependencies=_FAMILY,
             responses={404: {"model": ErrorResponse,
                              "description": "No gallery frame with that id."}})
    async def guard_gallery_image(eid: str):
        """Raw JPEG bytes for one gallery entry, or 404.

        The id is validated + confined to the gallery root inside
        ``read_image`` (path-traversal-safe), so a crafted id can't read an
        arbitrary file."""
        data = GuardGallery().read_image(eid)
        if data is None:
            return JSONResponse(
                {"ok": False, "error": "gallery frame not found"}, status_code=404)
        return Response(content=data, media_type="image/jpeg")

    @app.get("/guard/latest_capture", tags=["control"], dependencies=_FAMILY,
             responses={404: {"model": ErrorResponse,
                              "description": "No viewable capture in the gallery."}})
    async def guard_latest_capture(prefer_detection: int = 0) -> JSONResponse:
        """M94 — the single capture the top-bar thumbnail should show.

        Read-only selector over the same tmpfs gallery as ``/guard/gallery``:
        by default the newest frame; with ``?prefer_detection=1`` the newest
        frame whose sidecar carries M86 CV detections, falling back to the
        plain newest when no detection-bearing frame exists. Returns
        ``{ok, id, ts, session, url, detections, via_detection}`` where
        ``url`` is the existing ``/guard/gallery/image/{id}`` route (this
        endpoint serves metadata only, never image bytes) and ``detections``
        is the list of detection labels on the chosen frame.

        PRIVACY: IDENTICAL gating to ``/guard/gallery`` — FAMILY tier, NOT
        gated on guard mode being currently engaged (the gallery is a
        historical record; see the module docstring). This route refuses
        exactly when the gallery refuses and adds no new camera surface.
        An empty/missing gallery is a 404 (the thumbnail hides itself)."""
        entries = GuardGallery().list_entries()
        if not entries:
            return JSONResponse(
                {"ok": False, "error": "no captures"}, status_code=404)
        chosen = entries[0]                      # newest-by-time
        via_detection = False
        if prefer_detection:
            for e in entries:                    # newest-first scan
                if e.get("detections"):
                    chosen = e
                    via_detection = True
                    break
        labels = [d.get("label", "?") for d in (chosen.get("detections") or [])]
        return JSONResponse({
            "ok": True,
            "id": chosen.get("id"),
            "ts": chosen.get("ts"),
            "session": chosen.get("session"),
            "url": f"/guard/gallery/image/{chosen.get('id')}",
            "detections": labels,
            "via_detection": via_detection,
        })
