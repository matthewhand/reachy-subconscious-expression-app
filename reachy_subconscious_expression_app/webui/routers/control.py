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
import threading
import time
from pathlib import Path

from fastapi import Form, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

# NOTE: three dots — live_contracts is a top-level module of the app package
# (reachy_subconscious_expression_app.live_contracts), the SAME module object
# server.py imports as ``from ..core import live_contracts``. Routers live one
# package deeper (webui.routers), hence ``...``.

from ...behaviours import camera_stream, sleep_lock, timed_sleep
from ...core import live_contracts

class _TimedSleepBody(BaseModel):
    model_config = {"extra": "forbid"}

    duration_s: int = Field(strict=True, ge=1, le=timed_sleep.MAX_DURATION_S)


# Glance webcam overlay ? Haar-only detector (no YOLO in the WebUI process).
_overlay_det_lock = threading.Lock()
_overlay_detector = None
_overlay_cache = {"at": 0.0, "payload": None}
_OVERLAY_MIN_INTERVAL_S = 0.45
_OVERLAY_GALLERY_FRESH_S = 3.0


def _overlay_dummy_yolo():
    """Empty YOLO callable so Haar hits never lazy-load ultralytics here."""
    return lambda _frame: []


def _get_overlay_detector():
    global _overlay_detector
    if _overlay_detector is None:
        from ...guard.vision import TieredDetector
        _overlay_detector = TieredDetector(yolo_loader=_overlay_dummy_yolo)
    return _overlay_detector


def _det_box_dict(d):
    bbox = d.get("bbox") if isinstance(d, dict) else getattr(d, "bbox", None)
    if not bbox or len(bbox) < 4:
        return None
    try:
        x, y, w, h = (int(bbox[0]), int(bbox[1]), int(bbox[2]), int(bbox[3]))
    except (TypeError, ValueError):
        return None
    if w <= 1 or h <= 1:
        return None
    if isinstance(d, dict):
        label = str(d.get("label") or "?")
        conf = d.get("confidence", d.get("score", 0.0))
        source = d.get("source")
    else:
        label = str(getattr(d, "label", "?") or "?")
        conf = getattr(d, "confidence", None)
        if conf is None:
            conf = getattr(d, "score", 0.0)
        source = getattr(d, "source", None)
    try:
        conf_f = round(float(conf), 3)
    except (TypeError, ValueError):
        conf_f = 0.0
    return {
        "label": label,
        "confidence": conf_f,
        "bbox": [x, y, w, h],
        "source": source,
    }


def _fresh_gallery_detections(now):
    """Newest gallery sidecar with real bboxes, only if captured recently."""
    try:
        from ...guard.gallery import GuardGallery
        entries = GuardGallery().list_entries(limit=12)
    except Exception:
        return None
    for e in entries or []:
        raw = e.get("detections") or []
        boxes = []
        for d in raw:
            item = _det_box_dict(d) if isinstance(d, dict) else None
            if item:
                boxes.append(item)
        if not boxes:
            continue
        try:
            ts = float(e.get("ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        if ts and (now - ts) <= _OVERLAY_GALLERY_FRESH_S:
            return {
                "detections": boxes,
                "ts": ts,
                "via": "gallery",
                "id": e.get("id"),
            }
        return None
    return None


def _haar_live_detections(jpeg):
    """Run existing Haar cascades on the live JPEG. Empty list if none."""
    import cv2
    import numpy as np
    arr = np.frombuffer(jpeg, dtype=np.uint8)
    frame = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if frame is None or getattr(frame, "size", 0) == 0:
        return [], 0, 0
    fh, fw = int(frame.shape[0]), int(frame.shape[1])
    det = _get_overlay_detector()
    found = det.detect(frame, deep_scan=False) or []
    out = []
    for d in found:
        item = _det_box_dict(d)
        if item:
            out.append(item)
    return out, fw, fh


def _jpeg_size(jpeg):
    """SOF width/height without a full decode. (0, 0) if unknown."""
    try:
        i = 2
        n = len(jpeg)
        while i < n - 8:
            if jpeg[i] != 0xFF:
                i += 1
                continue
            m = jpeg[i + 1]
            if m in (0xC0, 0xC1, 0xC2):
                h = int.from_bytes(jpeg[i + 5:i + 7], "big")
                w = int.from_bytes(jpeg[i + 7:i + 9], "big")
                return w, h
            if m in (0xD8, 0xD9):
                i += 2
                continue
            seglen = int.from_bytes(jpeg[i + 2:i + 4], "big")
            i += 2 + seglen
    except Exception:
        pass
    return 0, 0


def _camera_detections_haar_enabled() -> bool:
    """Whether GET /camera/detections may run Haar in the WebUI process (#46).

    Default ON (preserves behaviour). Set ``REACHY_CAMERA_DETECTIONS_HAAR=0``
    to skip in-process Haar and return gallery-only detections — use when the
    WebUI process must not do CV work (e.g. a constrained host).
    """
    import os

    return os.environ.get("REACHY_CAMERA_DETECTIONS_HAAR", "1").strip().lower() not in (
        "0",
        "false",
        "no",
        "off",
    )


def _camera_detections_payload():
    """JSON body for GET /camera/detections. Never raises into the route."""
    from ...behaviours import camera_stream
    from ...guard import settings as gs
    enabled = bool(gs.express_on_detection())
    stream_on = bool(camera_stream.enabled())
    now = time.time()
    empty = {
        "ok": True,
        "enabled": enabled,
        "stream": stream_on,
        "ts": now,
        "age_s": None,
        "frame_w": 0,
        "frame_h": 0,
        "via": None,
        "detections": [],
    }
    if not enabled:
        return empty
    with _overlay_det_lock:
        cached = _overlay_cache.get("payload")
        at = float(_overlay_cache.get("at") or 0.0)
        if cached is not None and (now - at) < _OVERLAY_MIN_INTERVAL_S:
            return cached
        jpeg = live_contracts.read_camera_frame()
        fw, fh = _jpeg_size(jpeg) if jpeg else (0, 0)
        gallery = _fresh_gallery_detections(now)
        detections = []
        via = None
        ts = now
        if gallery:
            detections = gallery["detections"]
            via = "gallery"
            ts = gallery["ts"]
        elif jpeg and _camera_detections_haar_enabled():
            try:
                detections, dw, dh = _haar_live_detections(jpeg)
                if dw:
                    fw, fh = dw, dh
                via = "haar" if detections else "haar_empty"
            except Exception:
                detections = []
                via = "haar_error"
        elif jpeg:
            # Haar disabled in-process (#46): report the frame but no CV work.
            via = "haar_disabled"
        age = (now - ts) if ts else None
        payload = {
            "ok": True,
            "enabled": enabled,
            "stream": stream_on,
            "ts": ts,
            "age_s": round(age, 3) if age is not None else None,
            "frame_w": fw,
            "frame_h": fh,
            "via": via,
            "detections": detections,
        }
        _overlay_cache["at"] = now
        _overlay_cache["payload"] = payload
        return payload


class _ConversationBody(BaseModel):
    """Navbar chat on/off — host-only gate, does not wake."""
    enabled: bool


class _NudgeBody(BaseModel):
    """Puppet pad: one commandable axis, relative ``delta_deg`` or absolute ``deg``."""
    joint: str
    delta_deg: float | None = None
    deg: float | None = None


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

    @app.post("/sleep/timed", tags=["control"], dependencies=_FAMILY, status_code=202)
    async def request_timed_sleep(body: _TimedSleepBody) -> JSONResponse:
        """Queue a validated timed sleep for the guardian to apply."""
        seconds = body.duration_s
        if not sleep_lock.enabled():
            return JSONResponse({"ok": False, "error": "sleep locking is disabled"}, status_code=409)
        if not live_contracts.write_guardian_request(live_contracts.VERB_SLEEP_FOR, arg=str(seconds)):
            return JSONResponse({"ok": False, "error": "guardian request could not be queued"}, status_code=500)
        return JSONResponse({
            "ok": True, "action": "sleep_for", "status": "queued", "duration_s": seconds,
        }, status_code=202)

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

    @app.post("/control/enable_motors", tags=["control"],
              dependencies=_TERMINATE_TIER,
              responses={500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def control_enable_motors() -> JSONResponse:
        """Issue #54 — the explicit re-enable after an e-stop. The e-stop is a
        sticky latch (wake / sleep-lock unlock / respawn never clear it);
        this writes the ``enable_motors`` verb so the guardian lifts it."""
        try:
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_ENABLE_MOTORS)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("control: enable_motors verb written")
            _write_activity_marker("UI: re-enabled motors after e-stop")
            return JSONResponse({"ok": True, "verb": live_contracts.VERB_ENABLE_MOTORS})
        except Exception as e:
            log.exception("enable_motors request failed")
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

    @app.get("/control/conversation", tags=["control"], dependencies=_FAMILY)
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
        """Reset the head to level. Writes a guardian verb so Guard/Sleep
        apply it on the live motor owner, and enqueues ``neutral_pose`` for
        the subconscious when it owns motors."""
        try:
            from ...core.motor_nudge import write_pose, zero_pose
            from ...core.queue import DesiresQueue
            from ...core.schema import MotionDesire
            write_pose(zero_pose())
            verb_ok = live_contracts.write_guardian_request(
                live_contracts.VERB_RESET_HEAD)
            queue = DesiresQueue()
            queue.enqueue(MotionDesire(
                source="reaction",
                intent="calm",
                prosody="calm",
                intensity=0.2,
                duration_hint_s=1.0,
                interruptible=True,
                primitives=["neutral_pose"],
            ))
            log.info("control: reset_head verb=%s + desire queued", verb_ok)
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

    def _enqueue_nudge_pose() -> None:
        from ...core.queue import DesiresQueue
        from ...core.schema import MotionDesire
        DesiresQueue().enqueue(MotionDesire(
            source="reaction",
            intent="calm",
            prosody="calm",
            intensity=0.2,
            duration_hint_s=1.0,
            interruptible=True,
            primitives=["nudge_pose"],
        ))

    @app.get("/control/pose", tags=["control"], dependencies=_FAMILY)
    async def control_pose() -> JSONResponse:
        """Commanded puppet pose plus live operator-facing degrees."""
        from ...core.motor_nudge import JOINTS, operator_angles_from_joints, read_pose
        from ...subconscious.motor_state import read_joint_positions
        pose = read_pose()
        live = operator_angles_from_joints(read_joint_positions())
        limits = {
            name: {"min": spec["min"], "max": spec["max"], "label": spec["label"]}
            for name, spec in JOINTS.items()
        }
        return JSONResponse({"ok": True, "pose": pose, "live": live, "limits": limits})

    @app.post("/control/nudge", tags=["control"], dependencies=_FAMILY,
              responses={400: _ERR_400,
                         500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def control_nudge(body: _NudgeBody) -> JSONResponse:
        """Set one commandable axis. Accumulates pose, then enqueues a
        ``nudge_pose`` desire so the subconscious (motor owner) plays it —
        same sidecar pattern as reset_head. Does not call the SDK here.

        Relative ``delta_deg`` (max ±30°) or absolute ``deg`` (catalog limits).
        Exactly one of the two must be sent."""
        from ...core.motor_nudge import (
            JOINTS, MAX_ABS_DELTA_DEG, apply_absolute, apply_delta, clamp,
            snapshot_pose,
        )
        joint = (body.joint or "").strip().lower()
        if joint not in JOINTS:
            return JSONResponse(
                {"ok": False, "error": f"unknown joint {joint!r}",
                 "hint": "valid: " + ", ".join(JOINTS)},
                status_code=400)
        has_delta = body.delta_deg is not None
        has_abs = body.deg is not None
        if has_delta == has_abs:
            return JSONResponse(
                {"ok": False, "error": "provide delta_deg or deg (not both)"},
                status_code=400)
        try:
            if has_delta:
                delta = float(body.delta_deg)
                if abs(delta) > MAX_ABS_DELTA_DEG or abs(delta) < 1e-6:
                    return JSONResponse(
                        {"ok": False,
                         "error": f"delta_deg must be in ±{MAX_ABS_DELTA_DEG}°"},
                        status_code=400)
                pose = apply_delta(joint, delta, base=snapshot_pose())
                log.info("control: nudge_pose queued (%s %+0.1f°)", joint, delta)
                _enqueue_nudge_pose()
                return JSONResponse({
                    "ok": True, "action": "nudge",
                    "joint": joint, "delta_deg": delta, "pose": pose,
                })
            deg = clamp(joint, float(body.deg))
            pose = apply_absolute(joint, deg, base=snapshot_pose())
            log.info("control: nudge_pose queued (%s = %.1f°)", joint, deg)
            _enqueue_nudge_pose()
            return JSONResponse({
                "ok": True, "action": "nudge",
                "joint": joint, "deg": deg, "pose": pose,
            })
        except (TypeError, ValueError):
            return JSONResponse(
                {"ok": False, "error": "delta_deg/deg must be a number"},
                status_code=400)
        except Exception as e:
            log.exception("nudge request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    @app.post("/wake", tags=["control"], dependencies=_FAMILY,
              responses={500: {"model": ErrorResponse, "description": "Guardian request file write failed."}})
    async def request_wake(
        reason: str = Form("webui"),
        conversation: str = Form("true"),
        pad_view: str = Form(None),
    ) -> JSONResponse:
        """Signal the guardian to wake by writing the ``wake`` verb to the shared
        control channel — mirrors :func:`request_sleep` (env-overridable atomic write
        via ``live_contracts.write_guardian_request``; the guardian poll-loop runs the
        wake path). ``reason`` is echoed back to the operator.

        ``conversation`` (default true): when false/0/no, writes ``wake:no_conv`` so
        the robot energises without starting chat (Puppet tools pad). Conversation
        is Active-mode only. With ``pad_view=statue`` it writes ``wake:statue``
        instead: the guardian then waits in Statue for a wave or a wake-word
        (issue #48).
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
            # Statue pad (issue #48): body-only wake that then WAITS in
            # Statue (wave detector + wake-word) instead of plain no-chat.
            if truthy:
                wake_arg = None
            elif pad_view == "statue":
                wake_arg = "statue"
            else:
                wake_arg = "no_conv"
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_WAKE, arg=wake_arg,
            )
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("wake request written (reason=%s conversation=%s)",
                     reason, truthy)
            _write_activity_marker(
                f"UI: requested wake ({reason}"
                + ("" if truthy else ", no conversation") + ")")

            try:
                from reachy_subconscious_expression_app.behaviours import idle_mode
                from reachy_subconscious_expression_app.expression import animation_audio
                if pad_view == "statue":
                    idle_mode.set_config(enabled=False)
                elif pad_view == "animated" or pad_view == "chat":
                    idle_mode.set_config(enabled=True)
                    if pad_view == "animated":
                        animation_audio.set_sound_enabled(False)
            except Exception as conf_e:
                log.exception("failed to configure mode behaviors: %s", conf_e)

            return JSONResponse({
                "ok": True, "action": "wake", "reason": reason,
                "conversation": truthy,
            })
        except Exception as e:
            log.exception("wake request failed")
            return JSONResponse({"ok": False, "error": str(e)}, status_code=500)

    async def _read_statue_rest_reason(request: Request) -> str:
        """Issue #96 — form, empty body, or JSON ``reason`` (default webui)."""
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            try:
                body = await request.json()
            except Exception:
                body = {}
            if isinstance(body, dict):
                return str(body.get("reason") or "webui")
            return "webui"
        try:
            form = await request.form()
            return str(form.get("reason") or "webui")
        except Exception:
            return "webui"

    @app.post("/statue_rest", tags=["control"], dependencies=_FAMILY,
              responses={409: {"model": ErrorResponse,
                               "description": "Refused: sleep lock or e-stop."},
                         500: {"model": ErrorResponse,
                               "description": "Guardian request file write failed."}})
    async def request_statue_rest(request: Request) -> JSONResponse:
        """Issue #89 — motors-off Statue (Sleep -> Statue rest + peek).

        Writes the ``statue_rest`` verb. Accepts a form, an empty body, or
        JSON (``reason`` optional). Refused with a clear reason when the
        sleep lock or e-stop is set. Does not change the motors-on
        ``POST /wake`` + ``pad_view=statue`` path. No UI control.
        """
        reason = await _read_statue_rest_reason(request)
        try:
            from reachy_subconscious_expression_app.behaviours import (
                estop_latch, sleep_lock)
            if sleep_lock.is_locked():
                return JSONResponse(
                    {"ok": False, "error": "sleep lock is set"},
                    status_code=409)
            if estop_latch.is_latched():
                return JSONResponse(
                    {"ok": False, "error": "e-stop is set"},
                    status_code=409)
            ok = live_contracts.write_guardian_request(
                live_contracts.VERB_STATUE_REST)
            if not ok:
                raise RuntimeError("write_guardian_request returned False")
            log.info("statue_rest request written (reason=%s)", reason)
            _write_activity_marker(f"UI: requested statue rest ({reason})")
            return JSONResponse({
                "ok": True, "action": "statue_rest", "reason": reason,
                "verb": live_contracts.VERB_STATUE_REST,
            })
        except Exception as e:
            log.exception("statue_rest request failed")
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
            if arg is not None:
                from ...wakewords.mode_map import (
                    is_known_wake_model,
                    normalize_wake_model,
                )
                if not is_known_wake_model(arg):
                    return JSONResponse(
                        {"ok": False, "error": f"unknown wake model {arg!r}"},
                        status_code=400,
                    )
                arg = normalize_wake_model(arg)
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
        from reachy_subconscious_expression_app.conversation.transcript_hygiene import (
            is_noise_or_filler_transcript,
        )
        if is_noise_or_filler_transcript(body):
            log.info("simulate_text skipped noise/filler (chars=%d)", len(body))
            return JSONResponse({
                "ok": True, "skipped": "noise-or-filler", "chars": len(body),
            })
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
        guardian (or patrol, if Guard owns motors) and polls the result ring
        until status is ``done`` (or timeout). The wait loop uses
        ``asyncio.sleep`` so the event loop stays free (issue #36).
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
            last = live_contracts.look_at_result_for(query)
            if isinstance(last, dict):
                ts = float(last.get("ts") or 0.0)
                status = str(last.get("status") or "")
                reason = str(last.get("reason") or "")
                in_flight = status in _busy or reason in _busy
                if ts >= started - 0.05 and not in_flight:
                    last.setdefault("query", query)
                    return JSONResponse(last)
            await asyncio.sleep(0.2)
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

    def _camera_denial() -> str | None:
        if not camera_stream.enabled():
            return "camera stream disabled"
        guardian = live_contracts.read_live_guardian_state()
        if not isinstance(guardian, dict):
            return "guardian unavailable"
        if guardian.get("motor_estop"):
            return "motor emergency stop engaged"
        state = guardian.get("state")
        if state == "IDLE":
            return None  # Statue, including motors-off Statue rest.
        if state != "SLEEPING" and guardian.get("guard_mode_engaged") is True:
            return None
        return "camera requires Statue or Guard mode"

    def _camera_forbidden(reason: str) -> JSONResponse:
        return JSONResponse({"ok": False, "error": reason}, status_code=403)

    @app.get("/camera/latest.jpg", tags=["control"], dependencies=_FAMILY)
    async def camera_latest_jpg() -> Response:
        """Latest published JPEG while streaming is enabled in Statue or Guard."""
        if denial := _camera_denial():
            return _camera_forbidden(denial)
        frame = live_contracts.read_camera_frame()
        age = live_contracts.camera_frame_age_s() if frame else None
        if denial := _camera_denial():
            return _camera_forbidden(denial)
        if not frame:
            return JSONResponse(
                {"ok": False, "reason": "no_frame"}, status_code=404)
        headers = {"Cache-Control": "no-store"}
        if age is not None:
            headers["X-Frame-Age-S"] = f"{age:.1f}"
        return Response(content=frame, media_type="image/jpeg", headers=headers)

    @app.get("/camera/latest", tags=["control"], dependencies=_FAMILY)
    async def camera_latest_meta() -> JSONResponse:
        denial = _camera_denial()
        frame = live_contracts.read_camera_frame() if not denial else None
        age = live_contracts.camera_frame_age_s() if frame else None
        denial = denial or _camera_denial()
        return JSONResponse({
            "ok": bool(frame) and not denial,
            "age_s": None if denial else age,
            "stale": bool(denial) or age is None or age > 15.0,
            "bytes": len(frame) if frame and not denial else 0,
            "url": "/camera/latest.jpg",
            "blocked": denial,
        }, headers={"Cache-Control": "no-store"})

    @app.post("/camera/capture", tags=["control"], dependencies=_FAMILY)
    async def camera_capture() -> JSONResponse:
        """Ask the guardian to publish one live frame. No motors."""
        if denial := _camera_denial():
            return _camera_forbidden(denial)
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
            if denial := _camera_denial():
                return _camera_forbidden(denial)
            age = live_contracts.camera_frame_age_s()
            if age is not None and age < 3.0:
                # Prefer a frame newer than this request.
                p = live_contracts.camera_frame_file()
                try:
                    if p.stat().st_mtime >= before_t - 0.2:
                        if denial := _camera_denial():
                            return _camera_forbidden(denial)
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
        with camera_stream.live_viewer():
            yield from S._guard_frame_generator(
                boundary=_CAM_STREAM_BOUNDARY,
                poll_s=0.15,
                allowed=lambda: _camera_denial() is None,
            )

    @app.get("/camera/stream.mjpg", tags=["control"], dependencies=_FAMILY)
    async def camera_mjpeg():
        """MJPEG while streaming is enabled in Statue or Guard.

        The frame generator is a sync iterator with ``time.sleep(0.15)``; it is
        wrapped in ``iterate_in_threadpool`` so it never blocks the event loop
        (#36 leftover). Stream ownership is unchanged (``camera_stream.live_viewer``).
        """
        from starlette.concurrency import iterate_in_threadpool

        if denial := _camera_denial():
            return _camera_forbidden(denial)
        return StreamingResponse(
            iterate_in_threadpool(_camera_mjpeg_generator()),
            media_type=f"multipart/x-mixed-replace; boundary={_CAM_STREAM_BOUNDARY}",
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/camera/detections", tags=["control"], dependencies=_FAMILY)
    async def camera_detections() -> JSONResponse:
        """Live detector boxes for the glance webcam overlay.

        Prefers a fresh Guard-gallery sidecar (YOLO/Haar boxes already written
        by the existing detector). If that capture is stale, runs the same
        ``TieredDetector`` Haar pass on the live camera JPEG. Haar-only in this
        process: YOLO is not loaded here (guardian already owns that). Boxes
        are original-frame pixels ``[x, y, w, h]`` ? never invented.
        """
        payload = await asyncio.to_thread(_camera_detections_payload)
        return JSONResponse(payload)
