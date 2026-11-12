"""Guard-mode camera stream routes (``/guard/stream``, ``/guard/status``).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change).

The privacy gate + frame generator (``_guard_mode_engaged``,
``_guard_frame_generator``) and the ``_GUARD_STREAM_BOUNDARY`` constant
DELIBERATELY stay defined in ``server.py``: the test suite reads
``server._GUARD_STREAM_BOUNDARY`` and patches ``server.live_contracts.<fn>``
(which those helpers read), so they must remain attributes of the ``server``
module. These two route handlers reference them through the live ``server``
module captured in ``register(app)`` — keeping the cross-process privacy gate
behaviour identical.
"""

from __future__ import annotations

from fastapi.responses import JSONResponse, StreamingResponse


def register(app) -> None:
    from .. import server as S

    _FAMILY = S._FAMILY
    ErrorResponse = S.ErrorResponse

    @app.get("/guard/stream", tags=["control"], dependencies=_FAMILY,
             responses={403: {"model": ErrorResponse,
                              "description": "Guard mode is not engaged — stream refused."}})
    async def guard_stream():
        """M86 — MJPEG live camera stream, gated on guard mode.

        PRIVACY GATE: before yielding ANY bytes we read the guardian state; if
        it's missing or ``guard_mode_engaged`` is not True we return 403 with a
        JSON body and never open the frame generator (no frame can leak). When
        engaged we return a ``multipart/x-mixed-replace`` stream whose generator
        re-checks guard mode every frame and ends the stream the instant it is
        disengaged."""
        if not S._guard_mode_engaged():
            return JSONResponse(
                {"ok": False, "error": "guard mode not engaged"}, status_code=403)
        return StreamingResponse(
            S._guard_frame_generator(),
            media_type=f"multipart/x-mixed-replace; boundary={S._GUARD_STREAM_BOUNDARY}",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/guard/status", tags=["control"], dependencies=_FAMILY)
    async def guard_status() -> JSONResponse:
        """M86 — whether the guard-mode camera stream is available right now.

        Read by the Signals "Guard" view so it can show the live feed only when
        guard mode is engaged. FAMILY tier, matching ``/guard/stream``. Also
        carries the live lock-on state (``locked_on`` / ``tracked_label``) so the
        Guard tab can show a "locked on: <label>" badge while the patrol is
        head-tracking a target. Also carries the live base position
        (``body_yaw`` / ``yaw_extent``, radians) so the Guard tab's angle slider
        can show where the robot is now vs. the requested angle."""
        locked_on, tracked_label = S._guard_lockon()
        body_yaw, yaw_extent = S._guard_position()
        # The sticky patrol on/off flag so the Guard tab's patrol toggle reflects
        # the live state (defaults True — automatic panning on — when unset).
        from ...core import live_contracts
        from ...guardian.guard_config import _guard_label_blacklist
        return JSONResponse({
            "guard_mode_engaged": S._guard_mode_engaged(),
            "locked_on": locked_on,
            "tracked_label": tracked_label,
            "body_yaw": body_yaw,
            "yaw_extent": yaw_extent,
            "patrol_enabled": live_contracts.read_patrol_enabled(),
            # The commanded head-pitch override (degrees) or null when the sweep
            # controls the head. Open-loop: the commanded target, not a readback.
            "head_pitch": live_contracts.read_head_pitch(),
            # Issue #43 — labels suppressed for announce/lock-on (inspectable).
            "label_blacklist": sorted(_guard_label_blacklist()),
        })
