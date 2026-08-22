"""Guardian lifecycle + simulation control routes.

Routes: ``/sleep``, ``/wake`` (M8), ``/control/terminate_motors`` (M59.4),
``/control/terminate_conversation`` (M59.5), ``/simulate/wake`` +
``/simulate/text`` (M71).

M53 — extracted verbatim from ``webui/server.py`` (PURE re-org, ZERO
behaviour change). Every one of these SIGNALS the guardian/conv app via the
shared file contracts (``live_contracts.write_guardian_request`` /
``completion_handler._inject_into_live_conv``); the WebUI is a sidecar and
never drives motors or the mic directly.

``live_contracts`` is imported here as the SAME module object server uses, so
any test that patches ``server.live_contracts.<fn>`` (an attribute on the
shared module) is observed by these handlers too. ``_TERMINATE_TIER`` is
derived from the captured ``_FAMILY`` exactly as in server.py. Handler bodies
are byte-identical (see ``routers/mcp_bridges.py`` for the pattern).
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

from fastapi import Form, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

# NOTE: three dots — live_contracts is a top-level module of the app package
# (reachy_subconscious_expression_app.live_contracts), the SAME module object
# server.py imports as ``from ..core import live_contracts``. Routers live one
# package deeper (webui.routers), hence ``...``.
from ...core import live_contracts


class _ConversationBody(BaseModel):
    """Navbar chat on/off — host-only gate, does not wake."""
    enabled: bool


def _write_activity_marker(message: str) -> None:
    """Write a short activity message so it appears in the top navbar via
    /ws/state signals.last_announce (and can be followed by animation
    messages from the subconscious)."""
    try:
        from ...core.announce_marker import write_announce_marker
        write_announce_marker(message)
    except Exception:
        pass  # best effort, never break UI actions


def register(app) -> None:
    from .. import server as S

    log = S.log
    _FAMILY = S._FAMILY
    _ERR_400 = S._ERR_400
    ErrorResponse = S.ErrorResponse

    # ---------- guardian sleep/wake (M8) -------------------------------------

    @app.post("/sleep", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse, "description": "Guardian request file write failed."}})
    async def request_sleep(reason: str = Form("webui")) -> JSONResponse:
        """Signal the guardian to sleep by writing the ``sleep`` verb to the shared
        control channel.

        The WebUI is a sidecar with no motor handle, so it never sleeps the robot
        directly — it writes a verb to ``live_contracts.write_guardian_request`` (the
        same atomic, env-overridable [REACHY_GUARDIAN_REQUEST_FILE] contract the M59+
        verbs use) and the guardian poll-loop runs the goto_sleep path. ``reason`` is
        echoed back to the operator; the guardian tags its own transition reason from
        the bare verb (single-line payload — the poll-loop's reason falls back to
        "request")."""
        try:
            ok = live_contracts.write_guardian_request(live_contracts.VERB_SLEEP)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("sleep request written (reason=%s)", reason)
            _write_activity_marker(f"UI: requested sleep ({reason})")
            return JSONResponse({"ok": True, "action": "sleep", "reason": reason})
        except Exception as e:
            log.exception("sleep request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # ---------- M59.4 / M59.5 — e-stop control verbs -------------------------
    #
    # Two destructive controls that SIGNAL the guardian rather than touching
    # hardware here: the WebUI writes a verb to the shared control channel
    # (live_contracts.write_guardian_request) and the guardian poll-loop
    # executes it. The WebUI is a sidecar with no motor handle, so it must
    # never disable motors / kill the conv process directly.
    #
    # Auth tier: FAMILY, matching the /sleep + /wake controls (same control
    # channel, same "operator in the room" trust model). See the report note
    # — these are destructive enough that an operator may want to promote them
    # to ADMIN; flip `_TERMINATE_TIER` to `_ADMIN` if so.
    _TERMINATE_TIER = _FAMILY

    @app.post("/control/terminate_motors", tags=["control"],
              dependencies=_TERMINATE_TIER,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def control_terminate_motors() -> JSONResponse:
        """M59.4 — signal the guardian to disable motors NOW (no goto_sleep
        animation). Writes the `kill_motors` verb to the shared control channel;
        the guardian executes it. The WebUI never touches motors directly."""
        try:
            ok = live_contracts.write_guardian_request(live_contracts.VERB_KILL_MOTORS)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("control: terminate_motors verb written")
            return JSONResponse({"ok": True, "verb": live_contracts.VERB_KILL_MOTORS})
        except Exception as e:
            log.exception("terminate_motors request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/control/terminate_conversation", tags=["control"],
              dependencies=_TERMINATE_TIER,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def control_terminate_conversation() -> JSONResponse:
        """M59.5 — signal the guardian to kill the conv LLM process and re-arm
        the wake word. Writes the `terminate_conv` verb to the shared control
        channel; the guardian executes it. The WebUI never kills the process
        directly."""
        try:
            ok = live_contracts.write_guardian_request(live_contracts.VERB_TERMINATE_CONV)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("control: terminate_conversation verb written")
            _write_activity_marker("UI: terminated conversation")
            return JSONResponse({"ok": True, "verb": live_contracts.VERB_TERMINATE_CONV})
        except Exception as e:
            log.exception("terminate_conversation request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.get("/control/conversation", tags=["control"])
    async def get_conversation() -> dict:
        """Host-only chat gate. Default ON. Does not wake."""
        from ..chat_gate import enabled as chat_enabled
        return {"enabled": chat_enabled()}

    @app.post("/control/conversation", tags=["control"], dependencies=_FAMILY)
    async def set_conversation(body: _ConversationBody) -> JSONResponse:
        """Enable/disable starting conversation (FAMILY). Off hangs up any live
        session via terminate_conv and does not POST /wake."""
        from ..chat_gate import set_enabled as set_chat_enabled
        set_chat_enabled(body.enabled)
        hung_up = False
        if not body.enabled:
            try:
                hung_up = bool(
                    live_contracts.write_guardian_request(
                        live_contracts.VERB_TERMINATE_CONV)
                )
                if hung_up:
                    _write_activity_marker("UI: chat off")
            except Exception:
                hung_up = False
        return JSONResponse({
            "ok": True,
            "enabled": body.enabled,
            "hung_up": hung_up,
        })

    # ---------- M86 — guard-mode enter/exit ----------------------------------
    #
    # Toggle the subconscious "guard" posture (camera-streaming watch mode)
    # from the dashboard, the same way the "alexa" action word does it by
    # voice. Like the e-stop verbs these SIGNAL the guardian via the shared
    # control channel (enter_guard / exit_guard are KNOWN_VERBS) rather than
    # touching motors here — the WebUI is a sidecar. The live engaged state is
    # read separately from GET /guard/status. FAMILY tier, matching the other
    # control verbs (operator-in-the-room trust model).

    @app.post("/guard/enter", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def guard_enter() -> JSONResponse:
        """M86 — signal the guardian to ENTER guard mode (watchful patrol).
        Writes the `enter_guard` verb to the shared control channel; the
        guardian executes it. No-op if already engaged."""
        try:
            ok = live_contracts.write_guardian_request(live_contracts.VERB_ENTER_GUARD)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("control: enter_guard verb written")
            _write_activity_marker("UI: requested guard mode")
            return JSONResponse({"ok": True, "verb": live_contracts.VERB_ENTER_GUARD})
        except Exception as e:
            log.exception("guard_enter request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/guard/exit", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def guard_exit() -> JSONResponse:
        """M86 — signal the guardian to EXIT guard mode (return to default
        behaviour). Writes the `exit_guard` verb to the shared control channel;
        the guardian executes it. No-op if not engaged."""
        try:
            ok = live_contracts.write_guardian_request(live_contracts.VERB_EXIT_GUARD)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("control: exit_guard verb written")
            _write_activity_marker("UI: exited guard mode")
            return JSONResponse({"ok": True, "verb": live_contracts.VERB_EXIT_GUARD})
        except Exception as e:
            log.exception("guard_exit request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/control/reset_head", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse,
                               "description": "Motor reset failed."}})
    async def control_reset_head() -> JSONResponse:
        """Reset the head to neutral (level, center) position. Useful after
        expressions/dances that leave the head tilted or facing down. Queues
        a motion desire if not in guard mode; disabled when guard owns motors."""
        try:
            from ...core.queue import DesiresQueue
            from ...core.schema import MotionDesire
            queue = DesiresQueue()
            queue.enqueue(MotionDesire(
                source="reaction",  # operator-triggered; "webui" is not a valid Source literal
                intent="calm",
                prosody="calm",
                intensity=0.2,
                duration_hint_s=1.0,
                interruptible=True,
                primitives=["neutral_pose"],  # Special marker for reset
            ))
            log.info("control: reset_head desire queued")
            return JSONResponse({"ok": True, "action": "reset_head"})
        except Exception as e:
            log.exception("reset_head request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/control/stand_up_straight", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse,
                               "description": "Motion enqueue failed."}})
    async def control_stand_up_straight() -> JSONResponse:
        """Square the robot to its neutral 'stand up straight' posture NOW — head
        up, antennas raised slightly, facing forward (the same neutral pose the
        guard patrol assumes at centre, using the operator's configured angles).

        Like /control/reset_head this enqueues a motion desire for the
        subconscious (the motor owner) rather than driving motors from the WebUI
        sidecar; it executes when the subconscious owns the motors and is a no-op
        while guard mode holds them (the patrol already stands straight at
        centre)."""
        try:
            from ...core.queue import DesiresQueue
            from ...core.schema import MotionDesire
            queue = DesiresQueue()
            queue.enqueue(MotionDesire(
                source="reaction",
                intent="calm",
                prosody="calm",
                intensity=0.2,
                duration_hint_s=1.0,
                interruptible=True,
                primitives=["stand_up_straight"],  # marker; see motion_executor
            ))
            log.info("control: stand_up_straight desire queued")
            return JSONResponse({"ok": True, "action": "stand_up_straight"})
        except Exception as e:
            log.exception("stand_up_straight request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/wake", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse, "description": "Guardian request file write failed."}})
    async def request_wake(
        reason: str = Form("webui"),
        conversation: str = Form("true"),
    ) -> JSONResponse:
        """Signal the guardian to wake by writing the ``wake`` verb to the shared
        control channel — mirrors :func:`request_sleep` (env-overridable atomic write
        via ``live_contracts.write_guardian_request``; the guardian poll-loop runs the
        wake path). ``reason`` is echoed back to the operator.

        ``conversation`` (default true): when false/0/no, writes ``wake:no_conv`` so
        the robot energises without starting chat (Puppet tools pad). Conversation
        is Active-mode only.
        """
        try:
            truthy = str(conversation).strip().lower() in (
                "1", "true", "yes", "on", "",
            )
            try:
                from ..chat_gate import enabled as _chat_on
                if not _chat_on():
                    truthy = False
            except Exception:
                pass
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_WAKE,
                arg=None if truthy else "no_conv",
            )
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("wake request written (reason=%s conversation=%s)",
                     reason, truthy)
            _write_activity_marker(
                f"UI: requested wake ({reason}"
                + ("" if truthy else ", no conversation") + ")")
            return JSONResponse({
                "ok": True, "action": "wake", "reason": reason,
                "conversation": truthy,
            })
        except Exception as e:
            log.exception("wake request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # ---------- M71: WebUI simulation controls --------------------------------
    #
    # Two operator-convenience controls so the robot can be exercised without
    # being in the room: simulate a wake-word hit, and inject a typed turn into
    # the live conversation. Both SIGNAL the live processes (guardian / conv app)
    # via the existing file contracts; the WebUI never drives motors or the mic.
    # Auth tier: FAMILY, matching the other control routes.

    @app.post("/simulate/wake", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def simulate_wake(model: str = Form("")) -> JSONResponse:
        """M71 — simulate a wake-word detection for ``model``, as if the mic heard
        it. Writes the ``simulate_wake:<model>`` verb to the shared control
        channel; the guardian's poll-loop runs the full wake path (persona switch
        + ack-flick + greet + conv start). An empty model lets the guardian pick
        its first armed model."""
        try:
            arg = (model or "").strip() or None
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_SIMULATE_WAKE, arg=arg)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("simulate_wake verb written (model=%r)", arg)
            return JSONResponse({
                "ok": True,
                "verb": live_contracts.VERB_SIMULATE_WAKE,
                "model": arg,
            })
        except Exception as e:
            log.exception("simulate_wake request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/simulate/text", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400,
                         500: {"model": ErrorResponse,
                               "description": "Inject-file write failed."}})
    async def simulate_text(text: str = Form(...),
                            role: str = Form("user")) -> JSONResponse:
        """M71 — deliver typed text to the live conversation as if spoken. Writes
        a JSONL line to the conv-inject inbox (``conv-inject.jsonl``) that the conv
        app tails. ``role`` defaults to ``"user"`` so the realtime LLM processes +
        responds (a real-time query); ``"system"`` injects a passive context note.

        See report: the conv-side tail consumer must honour ``role:"user"`` for the
        realtime response to fire end-to-end."""
        body = (text or "").strip()
        if not body:
            return JSONResponse({"ok": False, "error": "text must not be empty"},
                                status_code=400)
        role_norm = (role or "user").strip().lower()
        if role_norm not in ("user", "system"):
            role_norm = "user"
        try:
            from reachy_subconscious_expression_app.agents.completion_handler import (
                _inject_into_live_conv,
            )
            _inject_into_live_conv(body, role=role_norm)
            log.info("simulate_text injected (%d chars, role=%s)", len(body), role_norm)
            return JSONResponse({"ok": True, "role": role_norm, "chars": len(body)})
        except Exception as e:
            log.exception("simulate_text request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    # ---------- look-at / live camera (sidecar → guardian verb) --------------

    async def _read_look_at_query(request: Request) -> str:
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if isinstance(body, dict):
                return str(body.get("query") or body.get("label") or "")
        try:
            form = await request.form()
            return str(form.get("query") or form.get("label") or "")
        except Exception:
            return ""

    @app.post("/look_at", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400,
                         500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def look_at(request: Request) -> JSONResponse:
        """Locate ``query``: current frame, then a yaw/pitch seek if needed.

        The WebUI never drives motors. Writes ``look_at:<query>`` for the
        guardian (or patrol, if Guard owns motors) and polls the result file
        until status is ``done`` (or timeout).
        """
        query = (await _read_look_at_query(request)).strip()
        if not query:
            return JSONResponse(
                {"ok": False, "reason": "empty_query",
                 "error": "query must not be empty"},
                status_code=400)
        started = time.time()
        live_contracts.write_look_at_result({
            "ok": False, "reason": "pending", "status": "pending",
            "query": query, "ts": started,
        })
        try:
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_LOOK_AT, arg=query)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
        except Exception as e:
            log.exception("look_at request write failed")
            return JSONResponse({"ok": False, "reason": "queue_failed",
                                 "error": str(e), "query": query},
                                status_code=500)
        _write_activity_marker(f"UI: look at {query}")
        # Default wait=0: return as soon as the verb is queued so this
        # worker is not pinned for a 2-minute seek (GET /look_at stays live).
        # wait=1 (or a positive seconds budget) polls until status=done.
        wait_raw = request.query_params.get("wait", "0")
        try:
            wait_s = float(wait_raw)
        except (TypeError, ValueError):
            wait_s = 0.0
        if wait_s <= 0:
            return JSONResponse({
                "ok": True, "accepted": True, "status": "pending",
                "query": query, "poll": "/look_at",
            })
        deadline = time.monotonic() + min(180.0, max(0.2, wait_s))
        last = None
        _busy = ("pending", "seeking", "loading")
        while time.monotonic() < deadline:
            last = live_contracts.read_look_at_result()
            if isinstance(last, dict):
                ts = float(last.get("ts") or 0.0)
                status = str(last.get("status") or "")
                reason = str(last.get("reason") or "")
                in_flight = status in _busy or reason in _busy
                if ts >= started - 0.05 and not in_flight:
                    last.setdefault("query", query)
                    return JSONResponse(last)
            time.sleep(0.2)
        body = last if isinstance(last, dict) else {}
        body.update({"ok": False, "reason": "timeout", "query": query})
        return JSONResponse(body)

    @app.get("/look_at", tags=["control"], dependencies=_FAMILY)
    async def look_at_last() -> JSONResponse:
        """Last look-at outcome (may be stale)."""
        got = live_contracts.read_look_at_result()
        if not got:
            return JSONResponse({"ok": False, "reason": "none"})
        return JSONResponse(got)

    @app.get("/camera/latest.jpg", tags=["control"], dependencies=_FAMILY)
    async def camera_latest_jpg() -> Response:
        """Latest published camera JPEG (look-at / capture / guard)."""
        frame = live_contracts.read_camera_frame()
        if not frame:
            return JSONResponse(
                {"ok": False, "reason": "no_frame"}, status_code=404)
        age = live_contracts.camera_frame_age_s()
        headers = {"Cache-Control": "no-store"}
        if age is not None:
            headers["X-Frame-Age-S"] = f"{age:.1f}"
        return Response(content=frame, media_type="image/jpeg", headers=headers)

    @app.get("/camera/latest", tags=["control"], dependencies=_FAMILY)
    async def camera_latest_meta() -> JSONResponse:
        age = live_contracts.camera_frame_age_s()
        frame = live_contracts.read_camera_frame()
        return JSONResponse({
            "ok": frame is not None,
            "age_s": age,
            "stale": (age is None) or (age > 15.0),
            "bytes": len(frame) if frame else 0,
            "url": "/camera/latest.jpg",
        })

    @app.post("/camera/capture", tags=["control"], dependencies=_FAMILY)
    async def camera_capture() -> JSONResponse:
        """Ask the guardian to publish one live frame. No motors."""
        from ...behaviours import camera_stream
        if not camera_stream.enabled():
            return JSONResponse(
                {"ok": False, "error": "camera stream disabled"}, status_code=403)
        before = live_contracts.camera_frame_age_s()
        before_t = time.time()
        try:
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_CAPTURE)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
        except Exception as e:
            return JSONResponse(
                {"ok": False, "error": str(e)}, status_code=500)
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            age = live_contracts.camera_frame_age_s()
            if age is not None and age < 3.0:
                # Prefer a frame newer than this request.
                p = live_contracts.camera_frame_file()
                try:
                    if p.stat().st_mtime >= before_t - 0.2:
                        return JSONResponse({
                            "ok": True, "age_s": age,
                            "url": "/camera/latest.jpg",
                        })
                except OSError:
                    pass
            await asyncio.sleep(0.2)
        return JSONResponse({
            "ok": False, "reason": "timeout",
            "age_s": live_contracts.camera_frame_age_s(),
            "url": "/camera/latest.jpg",
        })

    _CAM_STREAM_BOUNDARY = "reachycamframe"

    def _camera_mjpeg_generator():
        from ...behaviours import camera_stream
        boundary = f"--{_CAM_STREAM_BOUNDARY}".encode("ascii")
        last: bytes | None = None
        while camera_stream.enabled():
            frame = live_contracts.read_camera_frame()
            if frame and frame != last:
                last = frame
                yield (
                    boundary + b"\r\n"
                    + b"Content-Type: image/jpeg\r\n"
                    + b"Content-Length: " + str(len(frame)).encode("ascii")
                    + b"\r\n\r\n"
                    + frame + b"\r\n"
                )
            time.sleep(0.15)

    @app.get("/camera/stream.mjpg", tags=["control"], dependencies=_FAMILY)
    async def camera_mjpeg():
        """MJPEG of the live JPEG contract, gated on the persistent stream toggle.

        Unlike /guard/stream this stays up while camera_stream is enabled, even
        when no browser tab is watching and even when Guard is off.
        """
        from ...behaviours import camera_stream
        if not camera_stream.enabled():
            return JSONResponse(
                {"ok": False, "error": "camera stream disabled"}, status_code=403)
        return StreamingResponse(
            _camera_mjpeg_generator(),
            media_type=f"multipart/x-mixed-replace; boundary={_CAM_STREAM_BOUNDARY}",
        )
