"""Express tab — operator-facing expression/dance picker over the
``/express/*`` family (M44).

The REST family (``webui/routers/express.py``) landed first; this page is
the human face on top of it. It renders the live primitive catalog
server-side (same shape as ``GET /primitives``: name + description +
primary mood category, sorted by name), and the Alpine component
(``static/express_picker.js``) drives the three existing safe endpoints:

- ``POST /express/preview``        — dry-run: show the resolved sequence
- ``POST /express/dance/{name}``   — enqueue one dance
- ``POST /express/emotion/{name}`` — enqueue one emotion

Sidecar contract unchanged: the page only ENQUEUES via those routes — the
subconscious motor-owner plays the desire on its next tick. The busy
indicator reads the M36 motor-state contract off the same ``/ws/state``
feed the Signals tab uses (``wsState.signals.motor_controller``), and the
fire button is disabled while a primitive is playing.

Mirrors the M53 ``register(app)`` pattern: ``_render`` / ``_FAMILY`` are
captured from the live ``server`` module inside ``register``. FAMILY tier,
same as the other operator tabs; the express POSTs carry their own tier.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse


def catalog_snapshot() -> dict:
    """Server-rendered copy of the ``GET /primitives`` catalog.

    Same per-entry shape (``name`` / ``description`` / primary
    ``mood_category``), sorted by name. Best-effort: a registry failure
    renders the page with empty lists instead of a 500 — the operator
    still gets the busy indicator and a visible "(0)" count.
    """
    try:
        from ...expression.primitives import default_registry
        from ...expression.primitive_tags import categories_for

        reg = default_registry()

        def _entry(p) -> dict:
            cats = categories_for(p.name)
            return {
                "name": p.name,
                "description": p.description or "",
                "mood_category": cats[0] if cats else None,
            }

        return {
            "dances": [_entry(p) for p in
                       sorted(reg.dances().values(), key=lambda p: p.name)],
            "emotions": [_entry(p) for p in
                         sorted(reg.emotions().values(), key=lambda p: p.name)],
        }
    except Exception:
        return {"dances": [], "emotions": []}


def register(app) -> None:
    from .. import server as S

    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/express", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def express_page(request: Request) -> HTMLResponse:
        """Render the Express tab — the picker UI. Render-only: catalog is
        baked in at render time; preview/fire/busy all go through the
        existing ``/express/*`` + ``/ws/state`` contracts."""
        cat = catalog_snapshot()
        if not cat["dances"] and not cat["emotions"]:
            S.log.debug("express page: catalog snapshot came back empty")
        return _render(request, "express", catalog=cat)
