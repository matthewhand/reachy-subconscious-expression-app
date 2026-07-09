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
    """Server-rendered copy of the live primitive catalog for Express.

    Per-entry: name, description, mood_category, has_sound, sound_allowed,
    plays_sound. When the ambient pick_filter is ``silent`` / ``sound``, the
    lists are pre-narrowed (UI can still filter further). Best-effort: a
    registry failure yields ``degraded=True`` + empty lists (never 500).

    ``degraded`` is True only when the library itself is empty or failed —
    not when the ambient pick filter merely empties the visible list.
    """
    empty = {
        "dances": [], "emotions": [], "audio_pick_filter": "all",
        "degraded": True,
        "counts": {
            "dances": 0, "emotions": 0, "total": 0, "library_total": 0,
        },
    }
    try:
        from ...expression.primitives import default_registry
        from ...expression.primitive_tags import categories_for

        reg = default_registry()

        try:
            from ...expression import animation_audio as aa
        except Exception:
            aa = None

        pick = aa.pick_filter() if aa else "all"

        def _entry(p) -> dict:
            cats = categories_for(p.name)
            has = aa.has_sound(p.name) if aa else False
            allowed = aa.sound_allowed(p.name) if aa else True
            return {
                "name": p.name,
                "description": p.description or "",
                "mood_category": cats[0] if cats else None,
                "has_sound": has,
                "sound_allowed": allowed,
                "plays_sound": bool(has and allowed),
            }

        dances = [_entry(p) for p in
                  sorted(reg.dances().values(), key=lambda p: p.name)]
        emotions = [_entry(p) for p in
                    sorted(reg.emotions().values(), key=lambda p: p.name)]
        library_total = len(dances) + len(emotions)

        # Honour ambient pick filter for the default list (random-pool policy).
        if aa and pick in ("silent", "sound"):
            def _ok(e: dict) -> bool:
                return (not e["plays_sound"]) if pick == "silent" else bool(e["plays_sound"])
            dances = [e for e in dances if _ok(e)]
            emotions = [e for e in emotions if _ok(e)]

        total = len(dances) + len(emotions)
        return {
            "dances": dances,
            "emotions": emotions,
            "audio_pick_filter": pick,
            # Library empty/fail only — pick-filter empties are not degraded.
            "degraded": library_total == 0,
            "counts": {
                "dances": len(dances),
                "emotions": len(emotions),
                "total": total,
                "library_total": library_total,
            },
        }
    except Exception:
        return empty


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
