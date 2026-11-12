"""Primitive + mood catalog routes (``/primitives``, ``/primitives/by_mood/{category}``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). PUBLIC: the machine-readable catalog of dances + emotion
primitives + the 12 M4 mood categories (M49.5).

The response models keep their original class names so the OpenAPI
``components/schemas`` entries are unchanged. ``_primary_mood_category`` is
used only by these two handlers, so it moves with them. Handler bodies are
byte-identical; the shared ``_ERR_404`` constant is captured from the live
``server`` module inside ``register(app)`` (see ``routers/mcp_bridges.py``).
"""

from __future__ import annotations

from fastapi.responses import JSONResponse
from pydantic import BaseModel


# ---------- M49.5 — primitive + mood catalog ----------------------------
#
# Closes critic 5 of the wave-9 fan-out: "20 dances + 81 emotion
# primitives + V/A/E mood model — the project's actual content
# vocabulary — are not addressable over HTTP." Before this, the only
# way to discover valid primitive names was to read source or scrape
# the WebUI HTML. Now HA automation authors, agents, and the future
# /express family can introspect the live catalog with one GET.

class PrimitiveCatalogEntry(BaseModel):
    """One entry in the GET /primitives `dances` or `emotions` list."""
    name: str
    description: str
    mood_category: str | None = None


class PrimitiveCatalogCounts(BaseModel):
    """Shape of the `counts` field — three integer totals."""
    dances: int
    emotions: int
    mood_categories: int


class PrimitiveCatalogResponse(BaseModel):
    """Shape of GET /primitives."""
    counts: PrimitiveCatalogCounts
    mood_categories: list[str]
    dances: list[PrimitiveCatalogEntry]
    emotions: list[PrimitiveCatalogEntry]


class PrimitiveByMoodEntry(BaseModel):
    """One entry in the GET /primitives/by_mood/{category} list."""
    name: str
    kind: str  # "dance" or "emotion"
    description: str


class PrimitiveByMoodResponse(BaseModel):
    """Shape of GET /primitives/by_mood/{category}."""
    mood_category: str
    count: int
    primitives: list[PrimitiveByMoodEntry]


class RecencyEntry(BaseModel):
    """One row of GET /primitives/recency — a primitive with recent fires."""
    name: str
    kind: str  # "dance" or "emotion"
    fires: int
    last_fired_ago_s: float
    load: float
    weight: float


class RecencyResponse(BaseModel):
    """Shape of GET /primitives/recency (M66 transparency view)."""
    enabled: bool
    window_s: float
    penalty: float
    count: int
    entries: list[RecencyEntry]


def _primary_mood_category(name: str) -> str | None:
    """Return the first (primary) mood category tagged for `name`, or None."""
    from reachy_subconscious_expression_app.expression.primitive_tags import categories_for
    cats = categories_for(name)
    return cats[0] if cats else None


def register(app) -> None:
    from .. import server as S

    _ERR_404 = S._ERR_404
    _FAMILY = S._FAMILY

    @app.get("/primitives", tags=["primitives"], response_model=PrimitiveCatalogResponse)
    async def primitives_catalog(audio: str = "all") -> JSONResponse:
        """Machine-readable catalog of every dance + emotion primitive plus the
        12 M4 mood categories. Senders should query this at start-up and pick
        names from it instead of hard-coding strings the receiver may not have.

        Per-primitive `description` comes from the dance/emotion library; if
        empty it's returned as the empty string (never omitted). Per-primitive
        `mood_category` is the primary (first) category from the M27 tags table,
        or null if the primitive is untagged.

        Query ``audio`` (``all`` | ``silent`` | ``sound``) filters to the
        Animation-audio policy pools so pickers can limit randomisation to
        silent-only (or sound-allowed) moves without re-implementing the catalog.
        """
        from reachy_subconscious_expression_app.expression.primitives import default_registry
        from reachy_subconscious_expression_app.expression.primitive_tags import CATEGORIES
        from reachy_subconscious_expression_app.expression import animation_audio as aa

        reg = default_registry()
        mode = (audio or "all").strip().lower()
        if mode not in aa.VALID_PICK_FILTERS:
            mode = "all"

        def _keep(name: str) -> bool:
            if mode == "all":
                return True
            if mode == "silent":
                return aa.is_silent_when_played(name)
            return aa.play_sound_for(name)

        dances_sorted = [p for p in sorted(reg.dances().values(), key=lambda p: p.name)
                         if _keep(p.name)]
        emos_sorted = [p for p in sorted(reg.emotions().values(), key=lambda p: p.name)
                       if _keep(p.name)]

        dances_payload = [
            {"name": p.name,
             "description": p.description or "",
             "mood_category": _primary_mood_category(p.name),
             "has_sound": aa.has_sound(p.name),
             "sound_allowed": aa.sound_allowed(p.name),
             "plays_sound": aa.play_sound_for(p.name)}
            for p in dances_sorted
        ]
        emos_payload = [
            {"name": p.name,
             "description": p.description or "",
             "mood_category": _primary_mood_category(p.name),
             "has_sound": aa.has_sound(p.name),
             "sound_allowed": aa.sound_allowed(p.name),
             "plays_sound": aa.play_sound_for(p.name)}
            for p in emos_sorted
        ]
        mood_categories = list(CATEGORIES)

        return JSONResponse({
            "counts": {
                "dances": len(dances_payload),
                "emotions": len(emos_payload),
                "mood_categories": len(mood_categories),
            },
            "audio_filter": mode,
            "mood_categories": mood_categories,
            "dances": dances_payload,
            "emotions": emos_payload,
        })

    @app.get("/primitives/animation_audio", tags=["primitives"], dependencies=_FAMILY)
    async def primitives_animation_audio_catalog() -> JSONResponse:
        """Settings-facing catalog: with-sound vs silent groups + pick_filter."""
        from reachy_subconscious_expression_app.expression import animation_audio as aa
        return JSONResponse({"ok": True, **aa.catalog()})

    @app.put("/primitives/animation_audio", tags=["expression"],
             dependencies=_FAMILY)
    async def primitives_animation_audio_put(body: dict) -> JSONResponse:
        """Update master SFX gate, per-primitive allows, and/or pick_filter.

        Body examples::

            {"enabled": false}                 # master mute all sidecars
            {"name": "laughing1", "sound_allowed": false}
            {"updates": {"laughing1": false, "yes1": true}}
            {"pick_filter": "silent"}
        """
        from reachy_subconscious_expression_app.expression import animation_audio as aa
        try:
            volume_info: dict = {}
            if "enabled" in body and body["enabled"] is not None:
                # Completely silent (enabled=false) also zeros ALSA volume and
                # latches the previous %; re-enable restores it.
                volume_info = aa.set_sound_enabled(bool(body["enabled"])) or {}
            if "pick_filter" in body and body["pick_filter"] is not None:
                aa.set_pick_filter(str(body["pick_filter"]))
            if "updates" in body and isinstance(body["updates"], dict):
                aa.set_sound_allowed_bulk(
                    {str(k): bool(v) for k, v in body["updates"].items()}
                )
            if "name" in body and "sound_allowed" in body:
                aa.set_sound_allowed(str(body["name"]), bool(body["sound_allowed"]))
            payload = {"ok": True, **aa.catalog()}
            if volume_info:
                if "volume_pct" in volume_info:
                    payload["volume_pct"] = volume_info["volume_pct"]
                if "volume_restored" in volume_info:
                    payload["volume_restored"] = volume_info["volume_restored"]
                if "pre_silent_volume" in volume_info:
                    payload["pre_silent_volume"] = volume_info["pre_silent_volume"]
            return JSONResponse(payload)
        except ValueError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.get("/primitives/by_mood/{category}", tags=["primitives"],
             response_model=PrimitiveByMoodResponse,
             responses={404: _ERR_404})
    async def primitives_by_mood(category: str) -> JSONResponse:
        """Subset of the catalog tagged with the given mood category. Convenience
        wrapper around `primitives_for(category)` — filtered to names that
        actually exist in the live registry, with kind + description attached.

        Unknown category → 404 with the list of valid categories so the client
        can self-correct.
        """
        from reachy_subconscious_expression_app.expression.primitives import default_registry
        from reachy_subconscious_expression_app.expression.primitive_tags import (
            CATEGORIES, primitives_for,
        )

        if category not in CATEGORIES:
            return JSONResponse(
                {"ok": False,
                 "error": (f"unknown mood category {category!r}; "
                           f"valid: {list(CATEGORIES)}")},
                status_code=404,
            )

        reg = default_registry()
        all_primitives = reg.all()
        names_in_category = primitives_for(category)  # type: ignore[arg-type]
        items = [
            {"name": n, "kind": all_primitives[n].kind,
             "description": all_primitives[n].description or ""}
            for n in sorted(names_in_category) if n in all_primitives
        ]
        return JSONResponse({
            "mood_category": category,
            "count": len(items),
            "primitives": items,
        })

    @app.get("/primitives/recency", tags=["primitives"], dependencies=_FAMILY,
             response_model=RecencyResponse)
    async def primitives_recency() -> JSONResponse:
        """M66 — read-only view of the recency anti-repetition weights.

        The subconscious deprioritises recently/frequently played primitives
        (see ``recency.py``): each fire decays with a tunable half-life
        (``window_s``) and a name's selection weight is ``penalty ** load``.
        This endpoint surfaces the live decayed state so an operator can see
        WHY the robot is rotating away from a primitive — sorted
        most-penalised first. Pure read: it never mutates the store.
        """
        from reachy_subconscious_expression_app.expression.recency import default_store

        return JSONResponse(default_store().snapshot())
