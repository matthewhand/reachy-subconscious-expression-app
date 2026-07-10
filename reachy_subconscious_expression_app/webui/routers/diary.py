"""Activity diary page — expression/dance history + head-pose curation.

Opened from the topbar 📓 icon (not a main nav tab). Rolling log of every
expression/dance played (any mode) with head end-state after each move, plus
a per-primitive summary (safe / sometimes / avoid for facing-down or tilted).

Read-only over :mod:`reachy_subconscious_expression_app.behaviours.activity_diary`.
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
        """Activity history page (topbar diary icon). Data via /diary/data
        and /diary/summary."""
        return _render(request, "diary")

    @app.get("/diary/data", tags=["webui"], dependencies=_FAMILY)
    async def diary_data(offset: int = 0, limit: int = 100) -> JSONResponse:
        """Diary entries, newest first, paginated. ``{count, offset, limit,
        entries:[{ts, primitive, kind, mode, source, intent, sound_played,
        head:{pitch_deg, roll_deg, tilt_deg, ...}, facing_down, tilted}]}``.
        ``sound_played`` is true/false when known (sidecar SFX for that play)
        or omitted on legacy rows. Best-effort: empty when no diary yet."""
        return JSONResponse(read_activities(offset=offset, limit=limit))

    @app.get("/diary/summary", tags=["webui"], dependencies=_FAMILY)
    async def diary_summary(min_samples: int = 1) -> JSONResponse:
        """Per-primitive curation stats, worst-first: ``[{primitive, kind,
        count, mean_pitch_deg, worst_pitch_deg, mean_roll_deg, worst_roll_deg,
        facing_down_rate, tilted_rate, off_neutral_rate, verdict}]``. Verdict
        is avoid / sometimes / safe based on how often it ended off-neutral
        (facing-down or tilted)."""
        return JSONResponse({"rows": summarize(min_samples=max(1, min_samples))})
