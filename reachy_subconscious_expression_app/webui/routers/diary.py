"""Activity-diary tab — a rolling log of every expression/dance played (in any
mode) with the head end-state after each, plus a per-primitive curation summary
("which expressions leave the head facing down or tilted?").

Read-only operator view over :mod:`reachy_subconscious_expression_app.activity_diary`
(the motor paths write it). Mirrors the M53 ``register(app)`` pattern: shared
primitives (``_render``, ``_FAMILY``) are captured from the live ``server``
module inside ``register`` so handlers resolve them via the closure.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.responses import HTMLResponse, JSONResponse


def register(app) -> None:
    from .. import server as S
    from ...behaviours.activity_diary import read_activities, summarize

    _render = S._render
    _FAMILY = S._FAMILY

    @app.get("/diary", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def diary(request: Request) -> HTMLResponse:
        """Render the Diary tab — render-only; data comes from /diary/data
        and /diary/summary below."""
        return _render(request, "diary")

    @app.get("/diary/data", tags=["webui"], dependencies=_FAMILY)
    async def diary_data(offset: int = 0, limit: int = 100) -> JSONResponse:
        """Diary entries, newest first, paginated. ``{count, offset, limit,
        entries:[{ts, primitive, kind, mode, source, intent, head:{pitch_deg,
        roll_deg, tilt_deg, ...}, facing_down, tilted}]}``. Best-effort: empty
        when no diary yet."""
        return JSONResponse(read_activities(offset=offset, limit=limit))

    @app.get("/diary/summary", tags=["webui"], dependencies=_FAMILY)
    async def diary_summary(min_samples: int = 1) -> JSONResponse:
        """Per-primitive curation stats, worst-first: ``[{primitive, kind,
        count, mean_pitch_deg, worst_pitch_deg, mean_roll_deg, worst_roll_deg,
        facing_down_rate, tilted_rate, off_neutral_rate, verdict}]``. Verdict
        is avoid / sometimes / safe based on how often it ended off-neutral
        (facing-down or tilted)."""
        return JSONResponse({"rows": summarize(min_samples=max(1, min_samples))})
