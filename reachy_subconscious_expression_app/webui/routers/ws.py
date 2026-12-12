"""Live state feed websockets (``/ws/state``, ``/ws/joints``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change) for ``/ws/state``.

``/ws/joints`` is a lightweight high-rate feed for the Puppet 3D widget so
head/antenna motion is not capped at the 1 Hz dashboard snapshot rate.

``state_source`` is imported here as the SAME module object server.py uses
(``src``), so tests that patch ``src.<fn>`` on the shared module are
observed by this handler too. The ``_safe`` / ``_state_*`` header helpers
stay defined in ``server.py`` (tests monkeypatch them there); the handler
resolves them through the live ``server`` module at call time — same
pattern as ``routers/guard_stream.py``.
"""

from __future__ import annotations

import asyncio
import os
import time

from fastapi import WebSocket, WebSocketDisconnect

from .. import state_source as src
from ..voice_route import voice_route


def _joints_ws_interval_s() -> float:
    """Period for /ws/joints pushes. Default ~15 Hz; env REACHY_JOINTS_WS_HZ."""
    raw = os.environ.get("REACHY_JOINTS_WS_HZ", "15")
    try:
        hz = float(raw)
    except (TypeError, ValueError):
        hz = 15.0
    hz = max(1.0, min(30.0, hz))
    return 1.0 / hz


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
        # Issue #56 (C3): live state / joints are family-tier (cookie, bearer
        # header or ?token= on the handshake).
        if not await S._auth.authorize_websocket(ws, "family"):
            return
        await ws.accept()
        log.info("ws client connected")
        try:
            while True:
                extra = {}
                if ws.query_params.get("view") == "split":
                    extra["voice_route"] = S._safe(voice_route)
                await ws.send_json({
                    **extra,
                    "ts": time.time(),
                    "signals": src.signals_snapshot(),
                    "current_milestone": _milestone_payload(src.current_milestone()),
                    "header": {
                        "persona": S._safe(S._state_persona),
                        "voice_engine": S._safe(S._state_voice_engine),
                        "quiet_mode": S._safe(S._state_quiet),
                        "audio": S._safe(S._state_audio),
                        "camera_stream": S._safe(S._state_camera_stream),
                        "processing_scope": S._safe(S._state_processing_scope),
                        "think_cue": S._safe(S._state_think_cue),
                    },
                    # Motor rest / e-stop proxy for top-bar latch chip (also on GET /state).
                    "subconscious": S._safe(S._state_subconscious),
                    "conscious": S._safe(S._state_conscious),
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
                    # Notification bell badge (base.html) reads wsState.queue.pending.
                    "queue": S._safe(S._state_queue),
                    "agents": S._safe(S._state_agents),
                })
                await asyncio.sleep(1.0)
        except WebSocketDisconnect:
            log.info("ws client disconnected")

    @app.websocket("/ws/joints")
    async def ws_joints(ws: WebSocket) -> None:
        """High-rate joint feed for Puppet 3D (default ~15 Hz).

        Payload is deliberately small — only ``joint_positions`` from the
        motor-watchdog file — so the dashboard ``/ws/state`` can stay at 1 Hz
        without starving live head motion. Missing/offline joints →
        ``joint_positions: null`` (widget keeps last pose / neutral).
        """
        # Issue #56 (C3): live state / joints are family-tier (cookie, bearer
        # header or ?token= on the handshake).
        if not await S._auth.authorize_websocket(ws, "family"):
            return
        await ws.accept()
        log.info("ws joints client connected")
        interval = _joints_ws_interval_s()
        try:
            while True:
                jp = None
                motors_off = False
                try:
                    from ...subconscious.motor_state import (
                        read_joint_positions,
                        read_state,
                    )
                    jp = read_joint_positions()
                    st = read_state()
                    motors_off = bool(st and st.get("motors_at_rest"))
                except Exception:
                    jp = None
                await ws.send_json({
                    "ts": time.time(),
                    "joint_positions": jp,
                })
                await asyncio.sleep(1.0 if motors_off else interval)
        except WebSocketDisconnect:
            log.info("ws joints client disconnected")
