"""Request-verb polling, look-at one-shot, motor e-stop, and wake-cache prebuild mixin."""

from __future__ import annotations

import json
import math
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable  # noqa: F401

from ..core.schema import MotionDesire
from ..subconscious.state_machine import State


def _orch():
    from . import orchestrator

    return orchestrator


class _VerbLookAtMixin:
    def _cancel_look_at(self, reason: str, timeout_s: float = 3.0) -> None:
        """Cancel + join the look-at one-shot (issue #54)."""
        t = self._look_at_thread
        if t is None or not t.is_alive():
            return
        _orch().log.info("look_at: cancelling in-flight one-shot (%s)", reason)
        self._look_at_cancel.set()
        t.join(timeout=timeout_s)
        if t.is_alive():
            _orch().log.warning("look_at: one-shot did not exit within %.1fs — its "
                        "motor writes are gated off by the cancel flag", timeout_s)
        else:
            self._look_at_cancel.clear()
            self._look_at_busy = False

        # An SDK write already in progress can survive cancellation. The
        # writer releases its own pause in its finally block, after it returns.

    def _take_boot_rest(self) -> bool:
        """Issue #59 — one-shot: True for the first subconscious spawn of a
        rested (daemon-disabled, unlocked Statue/Sleep) boot only."""
        v = bool(self._boot_rest_pending)
        self._boot_rest_pending = False
        return v

    def _estop_latched(self) -> bool:
        """Issue #54: the sticky operator e-stop (``kill_motors``) is set."""
        return self._motor_estop.is_set()

    def _drop_reenable_after_kill(self, verbs, *, killed_in_batch: bool):
        """Issue #54: the request loop runs ``kill_motors`` ahead of the rest of
        a drained batch; an ``enable_motors`` in that same batch must not then
        lift the fresh e-stop (it may have been queued before the kill).

        Issue #60: ONLY a kill drained in this same batch drops the re-enable.
        A standalone ``enable_motors`` against an older (or boot-restored)
        latch is the operator's deliberate clear and must run — previously
        any latched e-stop swallowed it, so the latch could never be lifted
        from the WebUI or the verb."""
        if killed_in_batch and any(
                v[0] == _orch().live_contracts.VERB_ENABLE_MOTORS for v in verbs):
            _orch().log.warning("enable_motors dropped: kill_motors in the same "
                        "request batch")
            return [v for v in verbs
                    if v[0] != _orch().live_contracts.VERB_ENABLE_MOTORS]
        return verbs

    def enable_motors(self, reason: str = "manual") -> bool:
        """Issue #54 — the explicit operator re-enable after ``kill_motors``.

        Clears the sticky e-stop latch (guardian + live subconscious + the
        persisted file) and re-applies the wake-word policy (disarmed while
        e-stopped).

        Issue #60: re-enabling never stands Reachy up by itself. Motors stay
        at rest in the current mode (asleep, or a rested Statue when awake)
        until a real trigger — wake word, wave or desire — energises them.
        """
        was = self._motor_estop.is_set()
        _orch().log.warning("enable_motors verb (reason=%s, was_estopped=%s)", reason, was)
        self._motor_estop.clear()
        _orch().estop_latch.clear(reason=f"enable_motors:{reason}")
        if self._look_at_thread is None or not self._look_at_thread.is_alive():
            self._look_at_cancel.clear()
        svc = self._subconscious
        if svc is not None:
            try:
                svc.clear_estop()
            except Exception:
                _orch().log.debug("clear_estop failed", exc_info=True)
            # Issue #60: no energise here. The e-stop left the motors
            # torque-off in place, so treat that as a Statue rest: the next
            # wake / wave energises without yanking the torso to centre.
            if getattr(svc, "motors_resting", None) is not False:
                try:
                    svc.statue_rested = True
                except Exception:
                    _orch().log.debug("enable_motors: statue_rested flag failed",
                              exc_info=True)
        try:
            self._arm_wake_word()
        except Exception:
            _orch().log.debug("enable_motors: wake-word re-arm failed", exc_info=True)
        if (self.state.current != State.SLEEPING and self._wait_in_statue
                and self._statue_wait_allowed()):
            try:
                self._enter_statue("enable_motors")
            except Exception:
                _orch().log.debug("enable_motors: statue re-enter failed", exc_info=True)
        self._publish_state()
        self._record_mode("motor_wake")
        return True

    # Issue #56 (C2): request-file stat cadence inside the 1 s poll tick.
    REQUEST_POLL_FAST_S = 0.2

    # Startup: a request queue older than this was meant for a dead guardian.
    STALE_REQUEST_MAX_AGE_S = 10.0

    # Issue #56 (C6): republish the state file at least this often so WebUI
    # readers can tell a live guardian from a crashed one (updated_at age).
    HEARTBEAT_S = 5.0

    def _request_poll_loop(self) -> None:
        """Poll the guardian-request file for control verbs from the WebUI.

        Verbs (M8 sleep/wake + M59 e-stop pair):
          * ``sleep``         — animate to rest, then disable (existing M8).
          * ``wake``          — leave SLEEPING, re-energize (existing M8).
          * ``kill_motors``   — M59.4: disable motors NOW, no goto_sleep.
          * ``terminate_conv``— M59.5: SIGTERM the conv process, re-arm wakeword.

        Path is env-overridable (REACHY_GUARDIAN_REQUEST_FILE) via
        live_contracts. ``drain_guardian_requests`` takes the whole queue under
        the writers' flock (issue #56) and still parses a legacy multi-line
        ``action\\nreason`` payload. The WebUI
        now writes a single verb line through ``live_contracts.write_guardian_request``
        (like the M59+ verbs), so line 0 is always the verb token and the reason
        line is optional (absent → ``"request"``).
        """
        request_file = _orch().live_contracts.guardian_request_file()
        while not self._stop.is_set():
            # Issue #56 (C2): wake early when a request lands so an e-stop is
            # not held for the full 1 s tick + reconcile work. Cheap: one stat()
            # per REQUEST_POLL_FAST_S.
            deadline = _orch().time.monotonic() + 1.0
            while not self._stop.is_set():
                remaining = deadline - _orch().time.monotonic()
                if remaining <= 0:
                    break
                if self._stop.wait(min(self.REQUEST_POLL_FAST_S, remaining)):
                    break
                try:
                    if request_file.exists():
                        break
                except OSError:
                    pass
            if self._stop.is_set():
                continue
            # Take the whole queue under the writers' flock (no lost / doubled
            # verbs), then run any e-stop BEFORE the reconcile work below.
            try:
                verbs = _orch().live_contracts.prioritise_requests(
                    _orch().live_contracts.drain_guardian_requests(request_file))
            except Exception:
                _orch().log.exception("request drain failed")
                verbs = []
            killed_in_batch = False
            while verbs and verbs[0][0] in _orch().live_contracts.PRIORITY_VERBS:
                action, arg = verbs.pop(0)
                if action == _orch().live_contracts.VERB_KILL_MOTORS:
                    killed_in_batch = True
                try:
                    self._handle_request_verb(action, "request", arg=arg)
                except Exception:
                    _orch().log.exception("priority verb %r failed", action)
            # Issue #54: the e-stop jumps the queue, so an ``enable_motors``
            # drained in the same batch would otherwise lift a kill that was
            # requested AFTER it. A kill in the batch wins; drop the re-enable.
            verbs = self._drop_reenable_after_kill(
                verbs, killed_in_batch=killed_in_batch)
            # Conversation never outside Active; wake-word only in Sleep.
            try:
                self._enforce_conversation_active_only()
            except Exception:
                _orch().log.debug("enforce conversation gate failed", exc_info=True)
            try:
                self._reconcile_statue()
            except Exception:
                _orch().log.debug("statue reconcile failed", exc_info=True)
            try:
                self._reconcile_wake_word_sleep_only()
            except Exception:
                _orch().log.debug("enforce wake-word sleep-only failed", exc_info=True)
            try:
                self._reconcile_camera_stream()
            except Exception:
                _orch().log.debug("camera_stream reconcile failed", exc_info=True)
            try:
                self._reconcile_urgent_notify_wake()
            except Exception:
                _orch().log.debug("urgent notify wake reconcile failed", exc_info=True)
            # Queue-aware: process every remaining verb in FIFO order. Rapid
            # WebUI sequences (exit_guard → wake → terminate_conv) must not
            # last-writer-wins drop earlier verbs.
            for action, arg in verbs:
                try:
                    self._handle_request_verb(action, "request", arg=arg)
                except Exception:
                    _orch().log.exception(
                        "request verb %r failed; continuing queue", action
                    )

    # ---- look-at / live camera one-shots --------------------------------

    LOOK_AT_TIMEOUT_S = 130.0

    LOOK_AT_YAW_CLAMP = 0.85

    LOOK_AT_SETTLE_S = 0.55

    def _handle_capture_verb(self) -> None:
        """Publish one live JPEG. No motors. Best-effort."""
        try:
            from ..behaviours import camera_stream
            if not camera_stream.enabled():
                _orch().log.info("capture verb ignored — camera stream off")
                return
        except Exception:
            pass
        if self._sleeping():
            return
        try:
            jpeg = self._grab_live_jpeg()
            if jpeg and self._publish_camera_frame(jpeg):
                _orch().log.info("capture verb: published %d-byte frame", len(jpeg))
            else:
                _orch().log.warning("capture verb: no frame")
        except Exception:
            _orch().log.exception("capture verb failed")

    def _handle_reset_head_verb(self) -> None:
        """Level the head in the current lifecycle. Never raises into the poll loop.

        Sleep: wake body-only, then pose. Guard: same shared handle as patrol
        (operator interrupt). Awake: cancel in-flight goto, then level pose.
        """
        from ..core.motor_nudge import write_pose, zero_pose
        if self._motor_estop.is_set():
            _orch().log.info("reset_head: blocked by e-stop")
            return
        if self._sleep_locked():
            self._note_sleep_lock_block("reset_head")
            return
        try:
            write_pose(zero_pose())
            self._nudge_pose = zero_pose()
        except Exception:
            pass
        if self.state.current == State.SLEEPING:
            try:
                self.wake(reason="reset_head", start_conversation=False)
            except Exception:
                _orch().log.warning("reset_head: wake failed", exc_info=True)
                return
        reachy = self._reachy
        if reachy is None:
            _orch().log.info("reset_head: no robot handle — desire path will play it")
            return
        # Issue #54 — go through the subconscious so its torque bookkeeping
        # stays true (a direct enable left it "resting" with torque on, so the
        # Statue rest never re-armed). Direct enable only without a service.
        if not self._ensure_motors_energized("reset_head", timeout_s=6.0):
            try:
                enable = getattr(reachy, "enable_motors", None)
                if callable(enable) and self._subconscious is None:
                    enable()
            except Exception:
                pass
        for name in ("cancel_all_goto", "stop_goto", "cancel_goto", "stop_move"):
            fn = getattr(reachy, name, None)
            if callable(fn):
                try:
                    fn()
                    break
                except Exception:
                    pass
        pose = self._guard_head_pose(pitch_deg=0.0, yaw_deg=0.0)
        try:
            # body_yaw=None: level the head without re-centring the torso
            # (issue #54).
            if pose is not None:
                reachy.goto_target(head=pose, duration=0.8, body_yaw=None)
            else:
                from reachy_mini.utils import create_head_pose  # type: ignore
                reachy.goto_target(
                    head=create_head_pose(pitch=0.0, yaw=0.0, degrees=True),
                    duration=0.8, body_yaw=None)
            _orch().log.info("reset_head: leveled")
        except Exception:
            _orch().log.warning("reset_head: goto_target failed", exc_info=True)

    def _handle_nudge_verb(self, arg: str) -> None:
        """Puppet joint nudge. Never raises into the request poll loop.

        Accumulates relative degrees, then one ``goto_target`` (head pose +
        base yaw + antennas). E-stop / no robot / sleep → no-op. Guard: the
        patrol owns motors; a one-shot still uses the shared handle so the
        operator can pose, then the next pan overwrites.
        """
        from ..core.motor_nudge import clamp, parse_arg, world_look_yaw_deg, zero_pose
        parsed = parse_arg(arg)
        if parsed is None:
            _orch().log.warning("nudge: bad arg %r", arg)
            return
        if self._motor_estop.is_set():
            _orch().log.info("nudge: blocked by e-stop")
            return
        if self.state.current == State.SLEEPING:
            _orch().log.info("nudge: ignored — sleeping")
            return
        reachy = self._reachy
        if reachy is None:
            _orch().log.info("nudge: no robot handle")
            return
        # Issue #54 — out of a Statue rest, torque up before the direct goto.
        self._ensure_motors_energized("nudge", timeout_s=6.0)
        joint, delta = parsed
        pose = getattr(self, "_nudge_pose", None) or zero_pose()
        pose[joint] = clamp(joint, float(pose.get(joint, 0.0)) + delta)
        self._nudge_pose = pose
        from ..core.motor_nudge import (
            antennas_only_goto_kwargs, antennas_to_sdk, is_antenna_joint, note_last_joint,
        )
        note_last_joint(joint)
        # Antenna-only nudges must not move Stewart head / body yaw.
        if is_antenna_joint(joint):
            kw = antennas_only_goto_kwargs(pose, duration=0.35)
        else:
            yaw_rad = math.radians(pose["body_yaw"])
            if _orch()._guard_body_yaw_inverted():
                yaw_rad = -yaw_rad
            kw = {"body_yaw": yaw_rad, "duration": 0.35}
            try:
                from reachy_mini.utils import create_head_pose  # type: ignore
                look_yaw = world_look_yaw_deg(pose)
                try:
                    kw["head"] = create_head_pose(
                        pitch=pose["head_pitch"], yaw=look_yaw,
                        roll=pose["head_roll"], degrees=True)
                except TypeError:
                    kw["head"] = create_head_pose(
                        pitch=pose["head_pitch"], yaw=look_yaw,
                        degrees=True)
            except Exception:
                _orch().log.debug("nudge: create_head_pose failed", exc_info=True)
            # SDK antennas = [right, left]; +deg = raise (right motor negated).
            kw["antennas"] = antennas_to_sdk(pose)
        try:
            if not is_antenna_joint(joint):
                set_yaw = getattr(reachy, "set_target_body_yaw", None)
                yaw_rad = kw.get("body_yaw")
                if callable(set_yaw) and joint == "body_yaw" and yaw_rad is not None:
                    try:
                        set_yaw(yaw_rad)
                    except Exception:
                        pass
            reachy.goto_target(**kw)
            _orch().log.info("nudge: %s %+0.1f° → %s=%.1f°",
                     joint, delta, joint, pose[joint])
        except Exception:
            _orch().log.warning("nudge: goto_target failed", exc_info=True)

    def _handle_look_at_verb(self, query: str) -> None:
        """Dispatch POST /look_at. Never raises into the request poll loop."""
        q = (query or "").strip()
        if not q:
            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "empty_query", "query": "",
            })
            return
        if self._motor_estop.is_set():
            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "estop", "query": q,
            })
            return
        if self.state.current == State.SLEEPING:
            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "sleeping", "query": q,
            })
            return
        if self._reachy is None:
            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "no_robot", "query": q,
            })
            return
        if self._guard_mode_active:
            # Patrol owns motors — do not second-drive. Queue for the
            # next sweep step (on_look_at runs on the patrol thread).
            ok = _orch().live_contracts.write_look_at_request(q)
            _orch().live_contracts.write_look_at_result({
                "ok": False, "accepted": ok,
                "reason": "queued_for_patrol" if ok else "queue_failed",
                "query": q, "status": "pending" if ok else "failed",
            })
            if ok:
                _orch().log.info("look_at: guard engaged — queued %r for patrol", q)
            return
        # Off the request-poll thread so a slow detector cannot wedge e-stop.
        if self._look_at_thread is not None and self._look_at_thread.is_alive():
            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "busy", "query": q,
            })
            return
        self._look_at_cancel.clear()
        t = _orch().threading.Thread(
            target=self._look_at_oneshot, args=(q,),
            name="look-at-oneshot", daemon=True,
        )
        self._look_at_thread = t
        t.start()

    def _look_at_patrol_oneshot(self, query: str) -> None:
        """Patrol-thread look-at (Guard owns motors)."""
        self._look_at_oneshot(query, via_patrol=True)

    def _look_at_oneshot(self, query: str, *, via_patrol: bool = False) -> None:
        """Current frame, then a yaw/pitch seek, then centre. Writes result."""
        from ..guard import look_at as look_mod

        q = (query or "").strip()
        started = _orch().time.monotonic()
        paused_here = False
        looks_tried = 0
        try:
            if not via_patrol:
                if not self._lifecycle_lock.acquire(blocking=False):
                    self._look_at_finish(q, ok=False, reason="busy")
                    return
                try:
                    if (self._guard_motor_paused or self._guard_mode_active
                            or self._antenna_indicator_busy or self._look_at_aborted()
                            or self._motor_estop.is_set()):
                        self._look_at_finish(q, ok=False, reason="busy")
                        return
                    # Wake through the ordinary owner before pausing that owner.
                    self._ensure_motors_energized("look_at", timeout_s=6.0)
                    self._look_at_busy = True
                    paused_here = True
                finally:
                    self._lifecycle_lock.release()
                if not self._wait_subconscious_motor_idle(2.0):
                    self._look_at_finish(q, ok=False, reason="motor_busy")
                    return
            if self._motor_estop.is_set():
                self._look_at_finish(q, ok=False, reason="estop")
                return
            if not via_patrol and self._look_at_aborted():
                self._look_at_finish(q, ok=False, reason="cancelled")
                return

            # Exclusive RAM: unload wake models before the ~3 GB World load.
            # Look-at suspends Statue; the poll loop resumes it afterwards.
            self._drop_statue("look-at")
            self._record_mode("look_at")
            try:
                self._prepare_vision_budget()
            except Exception:
                _orch().log.debug("look_at: vision budget failed (non-fatal)",
                          exc_info=True)

            # Kick YOLO-World now so a current-frame miss can wait + seek.
            try:
                look_mod.infer_world  # attribute exists
                look_mod._kick_world_load()
            except Exception:
                pass

            _orch().live_contracts.write_look_at_result({
                "ok": False, "reason": "seeking", "status": "seeking",
                "query": q, "look": 0, "pitch": "current",
                "image_url": "/camera/latest.jpg",
            })

            hit, fw, fh = self._look_at_try_frame(q, look_mod)
            looks_tried = 1
            # Do not sweep until the open-vocab model is up — otherwise we
            # race through every look with empty detections.
            if hit is None and (
                look_mod.world_loading() or not look_mod.world_ready()
            ):
                _orch().live_contracts.write_look_at_result({
                    "ok": False, "reason": "seeking", "status": "seeking",
                    "query": q, "look": 0, "pitch": "loading_detector",
                    "image_url": "/camera/latest.jpg",
                })
                self._look_at_wait_world(look_mod, started, budget_s=25.0)
                hit, fw, fh = self._look_at_try_frame(q, look_mod)

            if hit is None and look_mod.seek_enabled():
                for look in look_mod.seek_plan():
                    if self._motor_estop.is_set():
                        self._look_at_finish(q, ok=False, reason="estop",
                                             looks=looks_tried)
                        return
                    if not via_patrol and self._look_at_aborted():
                        self._look_at_finish(q, ok=False, reason="cancelled",
                                             looks=looks_tried)
                        return
                    if _orch().time.monotonic() - started > self.LOOK_AT_TIMEOUT_S:
                        self._look_at_finish(q, ok=False, reason="timeout",
                                             looks=looks_tried, fw=fw, fh=fh)
                        return
                    yaw = float(look["yaw"])
                    pitch = look["pitch"]
                    looks_tried += 1
                    _orch().live_contracts.write_look_at_result({
                        "ok": False, "reason": "seeking", "status": "seeking",
                        "query": q, "look": looks_tried,
                        "yaw": yaw, "pitch": pitch,
                        "image_url": "/camera/latest.jpg",
                    })
                    _orch().log.info("look_at: seek look=%d yaw=%.2f pitch=%s",
                             looks_tried, yaw, pitch)
                    if not self._look_at_goto(yaw, pitch):
                        continue
                    _orch().time.sleep(self.LOOK_AT_SETTLE_S)
                    hit, fw, fh = self._look_at_try_frame(q, look_mod)
                    if hit is not None:
                        break

            if hit is None:
                reason = "not_found"
                if look_mod.world_loading() and not look_mod.world_ready():
                    reason = "loading_detector"
                self._look_at_finish(
                    q, ok=False, reason=reason, looks=looks_tried,
                    fw=fw, fh=fh, extra={
                        "world_available": look_mod.world_available(),
                        "world_ready": look_mod.world_ready(),
                    })
                return

            if not via_patrol and self._look_at_aborted():
                self._look_at_finish(q, ok=False, reason="cancelled",
                                     looks=looks_tried)
                return
            cx, cy = look_mod.frame_center(hit.bbox)
            off = look_mod.horiz_offset(cx, fw)
            self._apply_look_at_hit(hit, cx, cy, fw, off)
            if _orch().time.monotonic() - started < self.LOOK_AT_TIMEOUT_S:
                _orch().time.sleep(0.35)
                _frame2, jpeg2 = self._grab_live_frame()
                if jpeg2:
                    self._publish_camera_frame(jpeg2)
            self._look_at_finish(
                q, ok=True, reason="centered", looks=looks_tried,
                fw=fw, fh=fh, extra={
                    "label": hit.label,
                    "source": hit.source,
                    "confidence": hit.confidence,
                    "bbox": list(hit.bbox),
                    "cx": cx, "cy": cy,
                    "offset_x": off,
                    "via_patrol": via_patrol,
                    "sought": looks_tried > 1,
                })
            _orch().log.info(
                "look_at: centered on %r (%s conf=%.2f bbox=%s off=%.2f looks=%d)",
                q, hit.label, hit.confidence, hit.bbox, off, looks_tried,
            )
        except Exception:
            _orch().log.exception("look_at oneshot failed (query=%r)", q)
            self._look_at_finish(q, ok=False, reason="error", looks=looks_tried)
        finally:
            if paused_here:
                self._look_at_busy = False

    def _look_at_aborted(self) -> bool:
        """Issue #54 — cancelled (sleep / e-stop) or no longer awake."""
        return (self._look_at_cancel.is_set()
                or self._stop.is_set()
                or self.state.current == State.SLEEPING)

    def _look_at_try_frame(self, query: str, look_mod):
        """Grab + publish + locate. Returns (hit|None, fw, fh)."""
        frame, jpeg = self._grab_live_frame()
        if jpeg:
            self._publish_camera_frame(jpeg)
        if frame is None:
            return None, 1280, 720
        try:
            fh, fw = int(frame.shape[0]), int(frame.shape[1])
        except Exception:
            fh, fw = 720, 1280
        try:
            hit = look_mod.locate_in_frame(frame, query, jpeg=jpeg)
        except Exception:
            _orch().log.warning("look_at: locate raised", exc_info=True)
            hit = None
        return hit, fw, fh

    def _look_at_wait_world(self, look_mod, started: float, *, budget_s: float) -> None:
        deadline = min(started + self.LOOK_AT_TIMEOUT_S,
                       _orch().time.monotonic() + max(0.0, budget_s))
        while _orch().time.monotonic() < deadline:
            if self._look_at_aborted():
                return
            if look_mod.world_ready() or look_mod.world_available() is False:
                return
            if not look_mod.world_loading() and not look_mod.world_ready():
                return
            _orch().time.sleep(0.4)

    def _look_at_goto(self, yaw: float, pitch) -> bool:
        """Cooperative pan+nod. False if e-stop / no robot / goto failed."""
        reachy = self._reachy
        if reachy is None or self._motor_estop.is_set() \
                or self._look_at_cancel.is_set():
            return False
        yaw = max(-self.LOOK_AT_YAW_CLAMP, min(self.LOOK_AT_YAW_CLAMP, float(yaw)))
        self._active_target_yaw = yaw
        pose = self._guard_head_pose_for_hint(pitch)
        kw = {"body_yaw": yaw, "duration": 0.75}
        if pose is not None:
            kw["head"] = pose
        try:
            reachy.goto_target(**kw)
            return True
        except Exception:
            _orch().log.debug("look_at: seek goto failed", exc_info=True)
            return False

    def _look_at_finish(self, query: str, *, ok: bool, reason: str,
                        looks: int = 0, fw: int = 1280, fh: int = 720,
                        extra: dict | None = None) -> None:
        body = {
            "ok": ok, "reason": reason, "status": "done",
            "query": query, "looks": looks,
            "frame_w": fw, "frame_h": fh,
            "image_url": "/camera/latest.jpg",
        }
        if extra:
            body.update(extra)
        _orch().live_contracts.write_look_at_result(body)

    def _apply_look_at_hit(self, hit, cx: float, cy: float, frame_w: int,
                           offset: float) -> None:
        """look_at_image + a small clamped body pan. E-STOP still wins."""
        reachy = self._reachy
        if (reachy is None or self._motor_estop.is_set()
                or self._look_at_cancel.is_set()):
            return
        try:
            tx, ty = float(cx), float(cy)
            if _orch()._guard_body_yaw_inverted():
                tx = float(frame_w) - tx
            reachy.look_at_image(tx, ty)
        except Exception:
            _orch().log.debug("look_at: look_at_image failed", exc_info=True)
        if abs(offset) < 0.05:
            return
        # Same sense as _center_on_target: target on left (offset<0) → +app yaw.
        app_step = max(-0.14, min(0.14, -offset * 0.35))
        cur = float(getattr(self, "_active_target_yaw", 0.0) or 0.0)
        new_yaw = max(-self.LOOK_AT_YAW_CLAMP,
                      min(self.LOOK_AT_YAW_CLAMP, cur + app_step))
        self._active_target_yaw = new_yaw
        try:
            sety = getattr(reachy, "set_target_body_yaw", None)
            if callable(sety):
                sety(new_yaw)
            reachy.goto_target(body_yaw=new_yaw, duration=0.7)
        except Exception:
            _orch().log.debug("look_at: body pan failed", exc_info=True)

    def _grab_live_frame(self):
        """Return (bgr_frame | None, jpeg_bytes | None). Never raises."""
        reachy = self._reachy
        if reachy is None:
            return None, None
        try:
            from ..subconscious.service import hold_media
            hold_media(3.0)
        except Exception:
            pass
        try:
            media = getattr(reachy, "media", None)
            frame = media.get_frame() if media is not None else None
        except Exception:
            _orch().log.debug("look_at: get_frame failed", exc_info=True)
            try:
                from ..subconscious.service import reset_media_hold
                reset_media_hold()
            except Exception:
                pass
            return None, None
        if frame is None:
            return None, None
        from ..guard.look_at import encode_jpeg
        return frame, encode_jpeg(frame)

    def _grab_live_jpeg(self) -> bytes | None:
        _frame, jpeg = self._grab_live_frame()
        return jpeg

    def _handle_request_verb(self, action: str, reason: str = "request",
                             *, arg: str | None = None) -> None:
        """Dispatch a single control verb. Never raises (caller is the loop)."""
        try:
            if action == _orch().live_contracts.VERB_SLEEP_FOR:
                seconds = _orch().timed_sleep.parse_duration(arg)
                if seconds is None or not self._sleep_for(seconds):
                    _orch().log.warning("timed sleep request refused")
            elif action == _orch().live_contracts.VERB_SLEEP:
                # Issue #62 — ``sleep:plain`` (voice default) does NOT set the
                # sleep lock; ``sleep:lock`` ("lock sleep") does; a bare
                # ``sleep`` (WebUI Sleep button) keeps locking as before.
                _sa = (arg or "").strip().lower()
                if _sa in ("plain", "nolock", "voice"):
                    self.sleep(reason="voice")
                elif _sa in ("quiet", "schedule"):
                    # Sleep (quiet) window start: scheduled lock, no speech.
                    self.sleep(reason="schedule:window-start")
                elif _sa in ("lock", "voice-lock"):
                    self.sleep(reason="request:voice-lock")
                else:
                    self.sleep(reason=f"request:{reason}")
            elif action == _orch().live_contracts.VERB_STATUE_REST:
                result = self.request_statue_rest(reason)
                if isinstance(result, tuple):
                    ok, why = result
                else:
                    ok, why = bool(result), "refused"
                if not ok:
                    _orch().log.info("statue_rest verb refused: %s", why)
            elif action == _orch().live_contracts.VERB_WAKE:
                # wake / wake:no_conv / wake:puppet — body-only for Puppet
                # tools pad (motors up, no chat). Default starts conversation
                # (Active tab / legacy /wake).
                # wake:statue (issue #48) — WebUI Statue pad: motors up, no
                # chat, then wait in Statue for a wave / wake-word.
                # wake:statue_rest / rest / motors_off (issue #89) — motors-off
                # Statue rest; do NOT take the motors-on wake path.
                arg_l = (arg or "").lower()
                if arg_l in _orch().live_contracts.STATUE_REST_WAKE_ARGS:
                    result = self.request_statue_rest(reason)
                    if isinstance(result, tuple):
                        ok, why = result
                    else:
                        ok, why = bool(result), "refused"
                    if not ok:
                        _orch().log.info("wake:%s refused: %s", arg_l, why)
                    return
                statue = arg_l == "statue"
                body_only = statue or arg_l in (
                    "no_conv", "noconv", "puppet", "body",
                )
                if body_only and not statue:
                    # Explicit Puppet / body-only: Statue is no longer home.
                    self._wait_in_statue = False
                    self._leave_statue(f"wake:{arg_l}")
                # Deliberate operator/user wake — clears the sleep lock.
                self.wake(
                    reason=f"request:{reason}",
                    start_conversation=not body_only,
                    deliberate=True,
                )
                if body_only:
                    # Ensure chat is down even if it was already running.
                    self._stop_conversation(reason=f"wake_body_only:{arg}")
                    self._record_mode("webui")
                if statue:
                    self._wait_in_statue = True
                    if self._statue_wait_allowed():
                        self._enter_statue("webui")
            elif action == _orch().live_contracts.VERB_SLEEP_UNLOCK:
                self._sleep_unlock(reason=reason)
            elif action == _orch().live_contracts.VERB_KILL_MOTORS:
                self.kill_motors(reason=f"request:{reason}")
            elif action == _orch().live_contracts.VERB_ENABLE_MOTORS:
                self.enable_motors(reason=f"request:{reason}")
            elif action == _orch().live_contracts.VERB_TERMINATE_CONV:
                self.terminate_conv(reason=f"request:{reason}")
            elif action == _orch().live_contracts.VERB_HANDOFF_REALTIME:
                self._restart_conversation(reason="handoff_realtime")
            elif action == _orch().live_contracts.VERB_SIMULATE_WAKE:
                # M71: operator-simulated wake-word — run the full wake path
                # for the requested model (arg), score=1.0 as if mic-detected.
                # Sleep lock (docs/SLEEP_LOCK.md): ``simulate_wake:<model>,force``
                # (or ``simulate_wake:force``) is a deliberate wake and clears
                # the lock; a plain sim respects it (via _on_wake_event).
                parts = [t.strip() for t in (arg or "").split(",") if t.strip()]
                forced = any(t.lower() == "force" for t in parts)
                parts = [t for t in parts if t.lower() != "force"]
                arg = parts[0] if parts else None
                if forced and self._clear_sleep_lock(f"simulate_wake:{arg}"):
                    self._publish_state()
                model = arg or (self.wake_models[0] if self.wake_models else "okay_nabu")
                # M91: faithfulness — a sim wake bypasses the audio listener,
                # so without this it could wake the robot DURING the M89 hard
                # lockout (~10 s after sleep) that a REAL audio wake can never
                # cross. Honour the same lockout here: if the listener reports
                # wake hard-locked, DROP the sim. Only the hard lockout blocks
                # it — the low-sensitivity plateau does not, since a score=1.0
                # clears any raised threshold exactly like a clear real
                # utterance. Best-effort: never wedge the sim button.
                if self._wake_hard_locked():
                    # Armed realtime target (hey_mycroft) is exempt: the arm
                    # window lifts that model's post-sleep lockout so the
                    # button path is startable. Other models stay locked.
                    try:
                        from ..conversation import realtime_guard as _rt_guard
                        if _rt_guard.wants_realtime_chat(model):
                            _orch().log.info("simulate_wake %s: lockout lifted "
                                     "(realtime test armed)", model)
                        else:
                            _orch().log.info("simulate_wake suppressed: sleep lockout active")
                            return
                    except Exception:
                        _orch().log.info("simulate_wake suppressed: sleep lockout active")
                        return
                if self._estop_latched():
                    # Issue #54 — a simulated wake WORD obeys the same
                    # e-stop disarm as the real listener.
                    _orch().log.info("simulate_wake suppressed: e-stop latched")
                    return
                self._on_wake_event(model, score=1.0, simulated=True)
            elif action == _orch().live_contracts.VERB_ENTER_GUARD:
                # Idempotent for state, but for explicit UI clicks on the Guard
                # tab we still want to re-trigger the entry animation/gesture
                # even if already in guard mode.
                # force=True: UI must not be silently ignored mid-conversation
                # (LISTENING/…); voice path still uses force=False.
                if not self._guard_mode_active:
                    self._handle_guard_wake("webui", force=True)
                else:
                    _orch().log.info("enter_guard verb: guard already active — re-triggering entry animation for UI click")
                    try:
                        self._enqueue_announce_desire(
                            "Entering guard mode. I'll keep watch.",
                            reason="guard", with_primitive=True,
                        )
                    except Exception:
                        _orch().log.debug("replay guard entry announce failed (non-fatal)", exc_info=True)
            elif action == _orch().live_contracts.VERB_EXIT_GUARD:
                # Idempotent exit: mirror enter_guard — only toggle if active.
                if self._guard_mode_active:
                    self._handle_guard_wake("webui")
                else:
                    _orch().log.info("exit_guard verb: guard not active, no-op")
            elif action == _orch().live_contracts.VERB_LOOK_AT:
                self._handle_look_at_verb(arg or "")
            elif action == _orch().live_contracts.VERB_CAPTURE:
                self._handle_capture_verb()
            elif action == _orch().live_contracts.VERB_NUDGE:
                self._handle_nudge_verb(arg or "")
            elif action == _orch().live_contracts.VERB_RESET_HEAD:
                self._handle_reset_head_verb()
            else:
                _orch().log.warning("unknown guardian request action: %r", action)
        except Exception:
            _orch().log.exception("handling verb %r failed", action)

    # ---- M59.4 / M59.5 e-stop verbs -------------------------------------

    def kill_motors(self, reason: str = "manual") -> bool:
        """M59.4 — disable motors NOW with NO goto_sleep animation.

        Live bug (2026-07-12): e-stop only signalled the subconscious. When
        SLEEPING (subconscious torn down) or Guard owned antennas, kill was a
        no-op — antennas kept receiving ``set_target`` from the patrol mic tick
        / exit-stow and vibrated after "Terminate motors".

        Now:
          1. Raise ``_motor_estop`` so patrol stops antenna/body writes.
          2. Signal the guard patrol thread to exit immediately.
          3. Signal subconscious if it is up.
          4. Call ``disable_motors()`` on the shared Reachy handle if present
             (covers no-subconscious / wedged-patrol cases).
          5. Clear the desires queue.

        Lifecycle state is unchanged (motor e-stop ≠ sleep).
        """
        _orch().log.warning("kill_motors verb (reason=%s): e-stop — stop writers + disable",
                    reason)
        ok = False
        # 1) Freeze all motor-writing paths (patrol antennas, pans, finally).
        self._motor_estop.set()
        try:
            self._anim_handoff.abort("estop")
        except Exception:
            _orch().log.debug("anim-handoff abort on e-stop failed", exc_info=True)
        # …and persist it so a guardian restart / reboot keeps it latched.
        _orch().estop_latch.latch(reason=f"kill_motors:{reason}")
        # E-stop excludes Statue (no wave/wake-word chat while frozen).
        self._drop_statue("estop")
        # Issue #54 — and the wake word: a false hit used to clear the e-stop
        # and re-energise. Stays disarmed until enable_motors.
        self._disarm_wake_word()
        # Abort an in-flight look-at (its writes are e-stop gated anyway).
        self._look_at_cancel.set()
        # 2) Stop guard patrol ASAP (it is the antenna driver in Guard).
        try:
            self._guard_stop.set()
            if self._guard_mode_active:
                # Soft clear: loop exits on _guard_stop / _guard_mode_active.
                # Avoid full _exit_guard_mode (announce + stow motors) under e-stop.
                self._guard_mode_active = False
                self._guard_suppress_ambient = False
                self._guard_locked_on = False
                self._guard_tracked_label = None
                try:
                    self._publish_guard_state(False)
                except Exception:
                    pass
                ok = True
                _orch().log.warning("kill_motors: guard patrol signalled stop (no antenna stow)")
        except Exception:
            _orch().log.exception("kill_motors: guard stop failed (non-fatal)")
        # 3) Subconscious motor-owner path (when awake).
        subc = self._subconscious
        if subc is not None:
            try:
                subc.request_kill_motors()
                ok = True
            except Exception:
                _orch().log.exception("kill_motors: request_kill_motors raised")
        # 4) Direct disable on shared handle — required when subconscious is
        # gone (SLEEPING) or patrol was the only writer. Retry + antenna IDs
        # (live: disable can fail mid-reconnect with ConnectionError while
        # wake_up still re-torques antennas).
        reachy = self._reachy
        if reachy is not None:
            try:
                cancel = getattr(reachy, "cancel_move", None)
                if callable(cancel):
                    try:
                        cancel()
                    except Exception:
                        pass
                dis = getattr(reachy, "disable_motors", None)
                if callable(dis):
                    for attempt in range(3):
                        try:
                            dis()
                            ok = True
                            _orch().log.warning(
                                "kill_motors: disable_motors() on shared handle "
                                "(attempt %d)", attempt + 1)
                            break
                        except Exception:
                            _orch().log.warning(
                                "kill_motors: shared disable attempt %d failed",
                                attempt + 1, exc_info=True)
                            _orch().time.sleep(0.15)
                    try:
                        dis(ids=["left_antenna", "right_antenna"])
                        ok = True
                        _orch().log.warning(
                            "kill_motors: antenna torque-off on shared handle")
                    except Exception:
                        _orch().log.debug(
                            "kill_motors: antenna-only disable failed",
                            exc_info=True)
            except Exception:
                _orch().log.exception("kill_motors: shared-handle disable_motors failed")
        # 5) Drop any queued motion that would re-energize after e-stop.
        try:
            self.queue.clear()
            ok = True
        except Exception:
            _orch().log.exception("kill_motors: queue clear failed")
        try:
            from ..subconscious import motor_state
            motor_state.write_motors_resting()
        except Exception:
            _orch().log.debug("kill_motors: write_motors_resting failed", exc_info=True)
        if not ok:
            _orch().log.warning("kill_motors: no motor handle and no subconscious — "
                        "nothing to disable")
        try:
            self._publish_state()
        except Exception:
            _orch().log.debug("kill_motors: publish failed", exc_info=True)
        self._record_mode("estop")
        return ok

    def _prebuild_wake_cache_worker(self) -> None:
        """Background thread: synth every WAKE_GREETING under the configured
        network TTS model/seed (issue #159). Piper only when network synth
        fails. Guard alerts stay on the system/on-device voice.

        Tolerant of every failure mode: missing engine, voice load failure,
        disk-write failure. The motion executor falls through to live synth
        on cache miss.
        """
        try:
            from ..tts.engines import (
                get_engine,
                network_configured,
                resolve_announce_voice,
            )
            from ..tts.network_config import configured_tts_model, network_seed

            want_network = False
            try:
                want_network = bool(network_configured())
            except Exception:
                want_network = False

            engine_id, eng = (
                get_engine("network") if want_network else get_engine("piper")
            )
            if want_network and engine_id != "network":
                engine_id, eng = get_engine("piper")
                want_network = False

            if engine_id == "network":
                voice = resolve_announce_voice(engine_id="network", explicit=None)
            else:
                try:
                    voice = _orch().current_persona().voice
                except Exception:
                    _orch().log.exception(
                        "wake-cache: could not resolve current persona; aborting prebuild")
                    return
                voice = resolve_announce_voice(
                    engine_id=engine_id, explicit=voice)

            used_engine = engine_id
            model = configured_tts_model() if engine_id == "network" else "-"
            seed = network_seed() if engine_id == "network" else "-"

            def _synth_with(engine, text: str, vid: str):
                return engine.synthesize_to_wav(text, voice=vid)

            def _synth(text: str, vid: str):
                return _synth_with(eng, text, vid)

            cache_phrases = tuple(_orch().WAKE_GREETINGS)
            try:
                from ..expression.think_cue import FILLER_PHRASES
                cache_phrases = cache_phrases + tuple(FILLER_PHRASES)
            except Exception:
                _orch().log.debug("wake-cache: think-cue fillers unavailable",
                          exc_info=True)
            _orch().log.info(
                "wake-cache prebuild starting (engine=%s voice=%s model=%s "
                "seed=%s, %d phrases)",
                engine_id, voice, model, seed, len(cache_phrases),
            )
            built = _orch()._wake_cache.prebuild_wake_cache(
                cache_phrases, voice, synth_fn=_synth) or {}
            if engine_id == "network" and len(built) < len(cache_phrases):
                piper_id, peng = get_engine("piper")
                pvoice = resolve_announce_voice(
                    engine_id=piper_id, explicit=None)
                missing = [p for p in cache_phrases if (p, voice) not in built]
                _orch().log.warning(
                    "wake-cache: network synth missed %d phrase(s); "
                    "piper fallback engine=%s voice=%s",
                    len(missing), piper_id, pvoice,
                )
                # Cache under the network voice so the executor lookup hits.
                _orch()._wake_cache.prebuild_wake_cache(
                    missing, voice,
                    synth_fn=lambda text, vid, _e=peng, _pv=pvoice: (
                        _synth_with(_e, text, _pv)),
                )
                used_engine = "piper"
                self._schedule_wake_ack_retry()
            elif engine_id == "network":
                self._wake_ack_network_retries = 0

            self._last_prebuilt_voice = voice
            self._last_prebuilt_fp = _orch()._wake_cache.ack_config_fingerprint()
            self._last_prebuilt_engine = used_engine
            _orch().log.info("wake-cache prebuild engine used=%s", used_engine)
            # Guard alerts stay on the system/on-device voice (not the
            # wake greeting). Rebuild with piper rather than the greet engine.
            try:
                self._prebuild_guard_alert_cache()
            except Exception:
                _orch().log.exception("guard-cache prebuild failed (degraded; "
                              "lock-on will pay live-synth if needed)")
        except Exception:
            _orch().log.exception("wake-cache prebuild worker crashed (degraded; "
                          "first wakes will pay live-synth latency)")
