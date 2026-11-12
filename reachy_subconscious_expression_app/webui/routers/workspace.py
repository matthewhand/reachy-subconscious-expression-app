"""Pane workspace (issue #68): ``/workspace`` page + read-only ``/events`` feed.

``/workspace`` is a NEW route next to ``/glance`` and ``/lab`` (neither is
replaced). The page itself is a static shell; every datum comes from
endpoints that already exist and keep their own auth (family tier):
``/state``, ``/transcript``, ``/camera/stream`` (+ ``/camera/stream.mjpg``),
the guardian control verbs, and the new ``/events``.
"""

from __future__ import annotations

from fastapi import Query, Request
from fastapi.responses import HTMLResponse, JSONResponse

from ...audio import night_volume
from ...core import mode_history


def register(app) -> None:
    from .. import server as S
    from ..events import DEFAULT_LIMIT, DEFAULT_SINCE_S, MAX_LIMIT, MAX_SINCE_S, build_events

    _FAMILY = S._FAMILY

    @app.get("/workspace", response_class=HTMLResponse, tags=["webui"],
             dependencies=_FAMILY)
    async def workspace(request: Request) -> HTMLResponse:
        """Pane workspace shell (Conversation, Inspector, Controls, Camera,
        Score, Ambient face, Lab)."""
        return S.TEMPLATES.TemplateResponse(request, "workspace.html", {})

    @app.get("/events", tags=["state"], dependencies=_FAMILY)
    async def events_feed(
        since_s: float = Query(DEFAULT_SINCE_S, ge=1, le=MAX_SINCE_S,
                               description="Look-back window in seconds."),
        limit: int = Query(DEFAULT_LIMIT, ge=1, le=MAX_LIMIT),
    ) -> JSONResponse:
        """Unified read-only timeline for the Score pane, oldest -> newest:
        ``{ts_now, since_s, count, lanes_live, events:[{ts, lane, kind,
        label, dur}]}``. Lanes: moves (activity diary), sense (wake fires,
        lifecycle transitions, heard utterances, noise bursts), say
        (announcements, notifications). ``lanes_live.tools`` is false: no
        tool-call feed exists yet. Failure-isolated; family tier."""
        return JSONResponse(build_events(since_s, limit))


    @app.get("/events/modes", tags=["state"], dependencies=_FAMILY)
    def mode_events(
        since_s: int = Query(mode_history.WINDOW_S, ge=1, le=mode_history.WINDOW_S),
        limit: int = Query(mode_history.MAX_EVENTS, ge=1, le=mode_history.MAX_EVENTS),
    ) -> JSONResponse:
        """Recorded operating modes, quiet lock, volume cap and wake detections.

        FastAPI runs this synchronous read in its worker pool.
        """
        status = night_volume.status()
        payload = mode_history.read(since_s=since_s, limit=limit)
        payload["schedule"] = {key: status[key] for key in ("enabled", "start", "end", "volume_pct")}
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
