"""Direct body-language endpoints — the ``/express/*`` family (M49 phase 1,
deferred item, landed 2026-06-10).

Direct expression is the project's stated purpose, so it gets its own
endpoint family instead of hiding behind ``/notify`` (which exists for
*messages*) or the webui control buttons (which exist for *operators*):

- ``POST /express``                 — full MotionDesire-shaped request
- ``POST /express/dance/{name}``    — play one dance primitive by name
- ``POST /express/emotion/{name}``  — play one emotion primitive by name
- ``POST /express/preview``         — dry-run: resolve, validate, do NOT enqueue

All four follow the sidecar contract every other route obeys: the WebUI
never touches motors — it enqueues a ``MotionDesire`` and the subconscious
(the M1.7 motor-lock owner) plays it on its next tick. JSON-bodied from
birth (the M49 phase-3 direction), tagged ``expression``, family tier.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from ...core.schema import Intent, Prosody

# Markers the motion executor treats specially (see motion_executor: these
# are postures, not registry primitives, but they're valid `primitives`
# entries for an explicit request).
_POSTURE_MARKERS = frozenset({"neutral_pose", "stand_up_straight"})


class ExpressRequest(BaseModel):
    """Body of ``POST /express`` and ``POST /express/preview``."""
    model_config = ConfigDict(extra="forbid")

    intent: Intent
    prosody: Prosody = "calm"
    # Explicit primitive names; empty list = let the registry pick from
    # (intent, prosody). Names are validated against the live catalog.
    primitives: list[str] = Field(default_factory=list)
    intensity: float = Field(default=0.5, ge=0.0, le=1.0)
    duration_hint_s: float = Field(default=2.0, ge=0.0, le=6.0)
    interruptible: bool = True
    announce_text: str | None = None
    announce_voice: str | None = None
    announce_engine: str | None = None
    announce_instructions: str | None = None


class ExpressOverrides(BaseModel):
    """Optional body of the by-name routes. Everything has a default so the
    routes also work with an empty (or absent) JSON body."""
    model_config = ConfigDict(extra="forbid")

    prosody: Prosody = "calm"
    intensity: float = Field(default=0.5, ge=0.0, le=1.0)
    duration_hint_s: float = Field(default=2.0, ge=0.0, le=6.0)
    interruptible: bool = True
    announce_text: str | None = None
    announce_voice: str | None = None
    announce_engine: str | None = None
    announce_instructions: str | None = None


class ExpressResponse(BaseModel):
    """Shape of a successful enqueue."""
    ok: bool
    desire_id: str
    queue_depth: int
    primitives: list[str]


class ExpressPreviewResponse(BaseModel):
    """Shape of ``POST /express/preview`` — what WOULD play, nothing enqueued.

    ``sequence`` is the full ordered list the executor would play (M20.13
    multi-stage); ``primitive`` is its head, kept for the simple case.
    ``frames`` is an optional sampled trajectory for the 3D avatar (empty
    when the move cannot be evaluated off-robot)."""
    ok: bool
    would_enqueue: bool
    primitive: str | None
    sequence: list[str]
    kind: str | None
    description: str | None
    mood_category: str | None
    announce_instructions_resolved: str | None
    duration_s: float | None = None
    frames: list[dict] | None = None


def _posture_conflict(names: list[str], announce_text: str | None) -> str | None:
    """Reject combinations the executor would silently truncate.

    The motion executor's posture special-cases fire on mere membership
    (``if "neutral_pose" in desire.primitives``) and return BEFORE the TTS
    kickoff and sequence resolution — so a posture marker mixed with other
    primitives drops the others, and a posture marker with announce_text
    drops the announcement. Surface that as a 400 instead of a silent 200.
    """
    markers = [n for n in names if n in _POSTURE_MARKERS]
    if not markers:
        return None
    if len(names) > 1:
        return (f"posture marker {markers[0]!r} cannot be combined with other "
                f"primitives — the executor plays the posture reset alone")
    if announce_text:
        return (f"posture marker {markers[0]!r} cannot carry announce_text — "
                f"the executor's posture path returns before TTS")
    return None


def _unknown_primitives(names: list[str]) -> list[str]:
    """Names not in the live registry and not posture markers."""
    from ...expression.primitives import default_registry
    reg = default_registry()
    known = set(reg.dances()) | set(reg.emotions()) | _POSTURE_MARKERS
    return [n for n in names if n not in known]


def _enqueue(desire) -> JSONResponse:
    from ...core.queue import DesiresQueue
    # The enqueue ack's queue_depth is computed while the cross-process
    # flock is still held — report THAT, not a second racy depth() read
    # (the subconscious can drain between two lock acquisitions).
    ack = DesiresQueue().enqueue(desire)
    return JSONResponse({
        "ok": True,
        "desire_id": str(desire.id),
        "queue_depth": ack["queue_depth"],
        "primitives": list(desire.primitives),
    })


def register(app) -> None:
    from .. import server as S

    log = S.log
    _FAMILY = S._FAMILY
    _ERR_400 = S._ERR_400
    _ERR_404 = S._ERR_404
    ErrorResponse = S.ErrorResponse

    @app.post("/express", tags=["expression"], dependencies=_FAMILY,
              response_model=ExpressResponse,
              responses={400: _ERR_400,
                         500: {"model": ErrorResponse,
                               "description": "Motion enqueue failed."}})
    async def express(req: ExpressRequest) -> JSONResponse:
        """Enqueue a full expression desire — body language as a first-class
        request. With explicit ``primitives`` the subconscious plays exactly
        those (validated against ``GET /primitives``); with an empty list the
        registry picks one from (intent, prosody) exactly like a conscious-LLM
        desire. ``announce_*`` fields ride along unchanged (M28 per-utterance
        stage-directions included)."""
        unknown = _unknown_primitives(req.primitives)
        if unknown:
            return JSONResponse(
                {"ok": False,
                 "error": f"unknown primitives: {unknown!r}",
                 "hint": "valid names come from GET /primitives"},
                status_code=400)
        conflict = _posture_conflict(req.primitives, req.announce_text)
        if conflict:
            return JSONResponse({"ok": False, "error": conflict},
                                status_code=400)
        try:
            from ...core.schema import MotionDesire
            desire = MotionDesire(
                source="tool_call",
                intent=req.intent,
                prosody=req.prosody,
                primitives=req.primitives,
                intensity=req.intensity,
                duration_hint_s=req.duration_hint_s,
                interruptible=req.interruptible,
                announce_text=req.announce_text,
                announce_voice=req.announce_voice,
                announce_engine=req.announce_engine,
                announce_instructions=req.announce_instructions,
            )
            resp = _enqueue(desire)
            log.info("express: desire %s queued (intent=%s primitives=%s)",
                     desire.id, req.intent, req.primitives or "(registry pick)")
            return resp
        except Exception as e:
            log.exception("express enqueue failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    async def _express_by_name(name: str, kind: str,
                               ov: ExpressOverrides | None) -> JSONResponse:
        """Shared body of the two by-name routes. ``kind`` ∈ dance|emotion."""
        from ...expression.primitives import default_registry
        reg = default_registry()
        catalog = reg.dances() if kind == "dance" else reg.emotions()
        if name not in catalog:
            return JSONResponse(
                {"ok": False,
                 "error": f"unknown {kind} {name!r}",
                 "hint": f"valid {kind} names come from GET /primitives "
                         f"({len(catalog)} available)"},
                status_code=404)
        ov = ov or ExpressOverrides()
        try:
            from ...core.schema import MotionDesire
            desire = MotionDesire(
                source="tool_call",
                # Inert when primitives are explicit (the registry picker is
                # bypassed); kept neutral so traces read sensibly.
                intent="acknowledge",
                prosody=ov.prosody,
                primitives=[name],
                intensity=ov.intensity,
                duration_hint_s=ov.duration_hint_s,
                interruptible=ov.interruptible,
                announce_text=ov.announce_text,
                announce_voice=ov.announce_voice,
                announce_engine=ov.announce_engine,
                announce_instructions=ov.announce_instructions,
            )
            resp = _enqueue(desire)
            log.info("express: %s %r queued (desire %s)", kind, name, desire.id)
            return resp
        except Exception as e:
            log.exception("express %s enqueue failed", kind)
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/express/dance/{name}", tags=["expression"], dependencies=_FAMILY,
              response_model=ExpressResponse,
              responses={404: _ERR_404,
                         500: {"model": ErrorResponse,
                               "description": "Motion enqueue failed."}})
    async def express_dance(name: str,
                            ov: ExpressOverrides | None = None) -> JSONResponse:
        """Play one dance primitive by name. Optional JSON body tunes
        intensity / duration / announce fields; absent body = defaults."""
        return await _express_by_name(name, "dance", ov)

    @app.post("/express/emotion/{name}", tags=["expression"], dependencies=_FAMILY,
              response_model=ExpressResponse,
              responses={404: _ERR_404,
                         500: {"model": ErrorResponse,
                               "description": "Motion enqueue failed."}})
    async def express_emotion(name: str,
                              ov: ExpressOverrides | None = None) -> JSONResponse:
        """Play one emotion primitive by name. Optional JSON body tunes
        intensity / duration / announce fields; absent body = defaults."""
        return await _express_by_name(name, "emotion", ov)

    @app.post("/express/preview", tags=["expression"], dependencies=_FAMILY,
              response_model=ExpressPreviewResponse,
              responses={400: _ERR_400})
    async def express_preview(req: ExpressRequest) -> JSONResponse:
        """Dry-run of ``POST /express`` — resolves what WOULD play (explicit
        primitive, or the registry's pick for intent+prosody) plus the
        effective M28 stage-direction, without enqueuing anything. Lets a
        caller (or the WebUI) sanity-check a request before committing the
        motors to it."""
        unknown = _unknown_primitives(req.primitives)
        if unknown:
            return JSONResponse(
                {"ok": False,
                 "error": f"unknown primitives: {unknown!r}",
                 "hint": "valid names come from GET /primitives"},
                status_code=400)
        conflict = _posture_conflict(req.primitives, req.announce_text)
        if conflict:
            return JSONResponse({"ok": False, "error": conflict},
                                status_code=400)

        from ...expression.primitives import default_registry
        reg = default_registry()
        if req.primitives:
            # Mirror the executor: the whole list plays in order (M20.13).
            sequence = list(req.primitives)
            chosen = sequence[0]
        else:
            chosen = reg.pick_for_intent(req.intent, req.prosody)
            sequence = [chosen] if chosen else []

        kind = description = mood = None
        if chosen in reg.dances():
            kind, description = "dance", reg.dances()[chosen].description or ""
        elif chosen in reg.emotions():
            kind, description = "emotion", reg.emotions()[chosen].description or ""
        elif chosen in _POSTURE_MARKERS:
            kind, description = "posture", f"special posture marker {chosen!r}"
        if chosen and kind in ("dance", "emotion"):
            from ...expression.primitive_tags import categories_for
            cats = categories_for(chosen)
            mood = cats[0] if cats else None

        from ...tts.engines import resolve_instructions
        resolved = resolve_instructions(req.announce_instructions, req.prosody)

        frames: list[dict] = []
        duration_s = 0.0
        if chosen and kind in ("dance", "emotion"):
            try:
                from ...expression.preview_frames import sample_preview_frames
                frames, duration_s = sample_preview_frames(chosen, kind)
            except Exception:
                frames, duration_s = [], 0.0

        return JSONResponse({
            "ok": True,
            "would_enqueue": False,
            "primitive": chosen,
            "sequence": sequence,
            "kind": kind,
            "description": description,
            "mood_category": mood,
            "announce_instructions_resolved": resolved,
            "duration_s": duration_s,
            "frames": frames,
        })
