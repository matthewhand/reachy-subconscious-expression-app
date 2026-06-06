"""Guard-mode gallery routes (``/guard/gallery`` + ``/guard/gallery/image/{id}``).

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

from ...guard.gallery import GuardGallery


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    @app.get("/guard/gallery", tags=["control"], dependencies=_FAMILY)
    async def guard_gallery(offset: int = 0, limit: int = 60) -> JSONResponse:
        """List saved guard frames, newest first, PAGINATED.

        Returns ``{count, offset, limit, entries:[{id, ts, session, body_yaw,
        head_hint, detections}]}`` where ``count`` is the TOTAL number of frames
        and ``entries`` is one page (≤ ``limit``). Paging keeps the WebUI from
        rendering the whole RAM gallery into the DOM at once. ``limit`` is
        clamped to 1..200. Best-effort: a missing/empty gallery reads back as an
        empty list (200), never an error."""
        offset = max(0, offset)
        limit = max(1, min(limit, 200))
        g = GuardGallery()
        entries = g.list_entries(offset=offset, limit=limit)
        return JSONResponse({"count": g.count(), "offset": offset,
                             "limit": limit, "entries": entries})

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
