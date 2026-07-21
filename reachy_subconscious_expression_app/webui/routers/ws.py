"""Live state feed websocket (``/ws/state``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change).

``state_source`` is imported here as the SAME module object server.py uses
(``src``), so tests that patch ``src.<fn>`` on the shared module are
observed by this handler too. The ``_safe`` / ``_state_*`` header helpers
stay defined in ``server.py`` (tests monkeypatch them there); the handler
resolves them through the live ``server`` module at call time — same
pattern as ``routers/guard_stream.py``.
"""

from __future__ import annotations

import asyncio
import time

from fastapi import WebSocket, WebSocketDisconnect

from .. import state_source as src


def _diary_recent_safe() -> list:
    """Last 5 diary entries, newest-first. Empty list on any error."""
    try:
        from ...behaviours.activity_diary import read_activities
        return read_activities(offset=0, limit=5)["entries"]
    except Exception:
        return []


def _milestone_payload(m: src.Milestone | None) -> dict | None:
    if m is None:
        return None
    return {"id": m.id, "status": m.status, "title": m.title, "one_line": m.one_line}


def register(app) -> None:
    from .. import server as S

    log = S.log

    @app.websocket("/ws/state")
    async def ws_state(ws: WebSocket) -> None:
        """Push state snapshots at 1 Hz. M2 sends the announce-marker; later
        milestones will broadcast the real desires queue + state-machine
        transitions through this same channel.

        Also pushes a small ``header`` block (persona / voice engine /
        quiet-mode) so the global header chips can stay live without a
        second polling loop. Each sub-block is isolated via `_safe()`."""
        await ws.accept()
        log.info("ws client connected")
        try:
            while True:
                await ws.send_json({
                    "ts": time.time(),
                    "signals": src.signals_snapshot(),
                    "current_milestone": _milestone_payload(src.current_milestone()),
                    "header": {
                        "persona": S._safe(S._state_persona),
                        "voice_engine": S._safe(S._state_voice_engine),
                        "quiet_mode": S._safe(S._state_quiet),
                        "audio": S._safe(S._state_audio),
                    },
                    # Motor rest / e-stop proxy for top-bar latch chip (also on GET /state).
                    "subconscious": S._safe(S._state_subconscious),
                    # M75 — global top-bar noise ticker reads this off the same
                    # 1 Hz socket (no second polling loop). `_safe` so a missing
                    # ambient file never breaks the feed.
                    "ambient_noise": S._safe(S._state_ambient_noise),
                    # Guard recent-frame signal: newest gallery id + count, so the
                    # Guard tab refreshes its preview strip the instant the patrol
                    # saves a frame (id change) instead of on a fixed poll. `_safe`
                    # so an empty/offline gallery never breaks the feed.
                    "guard_frame": S._safe(S._state_guard_frame),
                    # Overview panel — guardian lifecycle state + persona (so the
                    # overview can switch from polling /state to this WS), plus the
                    # last 5 diary entries for the live activity feed.
                    "guardian": S._safe(S._state_guardian),
                    "current_persona": S._safe(S._state_persona),
                    "diary_recent": _diary_recent_safe(),
                })
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            log.info("ws client disconnected")
