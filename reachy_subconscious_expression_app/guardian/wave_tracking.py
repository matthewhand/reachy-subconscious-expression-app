"""Wave-to-chat, chat torso tracking, and active person tracking mixin for Guardian."""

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


class _WaveTrackingMixin:
    # ---- wave-to-chat (issue #48) -----------------------------------------

    # Pacing: one pose pass every WAVE_IDLE_INTERVAL_S while nobody is seen,
    # every WAVE_PERSON_INTERVAL_S while a person is in view, and back-to-back
    # (inference-bound: ~0.6 s at imgsz 320 on the loaded CM4, i.e. ~1.6 Hz)
    # while a hand is raised AND for WAVE_BURST_HOLD_S after the last raised
    # sample, so one blurred / mislocated wrist mid-wave doesn't drop the loop
    # back to slow sampling and lose the swings.
    WAVE_IDLE_INTERVAL_S = 0.8

    # Issue #82 — Statue idle default (~1.5 s); chat/active pacing unchanged.
    WAVE_STATUE_IDLE_INTERVAL_S = 1.5

    WAVE_PERSON_INTERVAL_S = 0.3

    WAVE_HEARTBEAT_S = 30.0

    WAVE_BURST_INTERVAL_S = 0.0

    WAVE_BURST_HOLD_S = 3.0

    # Skip pose when the tiny greyscale diff is still and nobody was seen
    # in this window (issue #82).
    WAVE_STILL_HOLD_S = 3.0

    # Issue #84 — changed-pixel fraction on the <=64 px grey+blur frame
    # after area-downsample. 0.02 skips typical webcam noise (>=80%) and
    # still fires on a hand-sized moving block. Overridable at runtime via
    # user_settings ``wave_diff_thresh``.
    # Issue #93 — after peek/torque-off or a mode change, wait
    # ``wave_settle_s`` then hard re-seed; if stage 1 stays hot with no
    # person for ``wave_reseed_s``, re-seed again.
    WAVE_DIFF_THRESH = 0.02

    WAVE_FORCE_POSE_S = 10.0

    STATUE_CAMERA_MAX_FPS = 3.0

    def _wave_interval(self, now: float | None = None) -> float:
        """Sleep before the next wave-loop pose pass (see pacing above)."""
        now = _orch().time.monotonic() if now is None else now
        if (self._wave.detector.hand_raised
                or now < getattr(self, "_wave_burst_until", 0.0)):
            return self.WAVE_BURST_INTERVAL_S
        if getattr(self, "_wave_person_seen", False):
            return self.WAVE_PERSON_INTERVAL_S
        if getattr(self, "_statue", False):
            try:
                from ..core import user_settings
                v = user_settings.get("wave_idle_interval_s")
                if v is not None:
                    return float(v)
            except Exception:
                pass
            return self.WAVE_STATUE_IDLE_INTERVAL_S
        return self.WAVE_IDLE_INTERVAL_S

    def _wave_loop(self) -> None:
        """Feed camera pose samples to the WaveToChatController. Best-effort:
        a tick that raises is logged and the loop continues."""
        _orch().log.info("wave-to-chat loop started")
        self._wave_stats_reset()
        while not self._stop.is_set():
            try:
                self._wave_heartbeat()
            except Exception:
                _orch().log.debug("wave heartbeat failed", exc_info=True)
            # Issue #84 — Sleep is audio-only. Park on the mode-change event
            # so we do not grab/decode frames, run frame-diff, or pose.
            if self._wave_sleeping():
                self._wave_wait_until_awake()
                continue
            tracking = self._chat_track_eligible()
            if tracking:
                interval = self._chat_track_interval()
            else:
                interval = self._wave_interval()
            self._wave_pace(interval)
            if self._stop.is_set():
                return
            if self._wave_sleeping():
                continue
            try:
                if tracking:
                    self._chat_track_tick()
                else:
                    self._chat_track_release()
                    self._wave_tick()
            except Exception:
                _orch().log.exception("wave-to-chat tick raised; continuing")

    # ---- chat tracking (issue #50) ----------------------------------------

    CHAT_TRACK_INTERVAL_S = 0.1   # pose inference (~0.5 s) paces the loop

    # Issue #56 (C8): while STT / the LLM's first tokens are in flight, the
    # tracker yields the CPU (one pose pass at most every this many seconds).
    CHAT_TRACK_BUSY_INTERVAL_S = 1.5

    def _chat_track_interval(self) -> float:
        try:
            from ..core import cpu_budget
            if cpu_budget.busy():
                return self.CHAT_TRACK_BUSY_INTERVAL_S
        except Exception:
            pass
        return self.CHAT_TRACK_INTERVAL_S

    def _anim_handoff_clear(self) -> None:
        try:
            self._anim_handoff.clear()
        except Exception:
            _orch().log.debug("anim-handoff clear failed", exc_info=True)

    def anim_gate(self):
        """Engaged + lock-on snapshot for subconscious animations."""
        from ..expression.anim_handoff import evaluate_gate, user_turn_age_s
        now = _orch().time.monotonic()
        chat = bool(self._chat_active())
        speaking = self.state.current == State.SPEAKING
        return evaluate_gate(
            chat_active=chat,
            user_turn_age_s=user_turn_age_s(),
            speaking=speaking,
            statue=bool(self._statue),
            sleeping=self.state.current == State.SLEEPING,
            idle=(self.state.current == State.IDLE and not chat
                  and not self._statue),
            wave_sampling=bool(self._statue) or (
                not chat and self._wave_eligible()),
            lock_held_s=self._tracker.lock_held_s(now),
            lock_error_deg=self._tracker.lock_error_deg,
        )

    def _chat_track_eligible(self) -> bool:
        from ..behaviours import chat_tracking
        return (self._reachy is not None
                and chat_tracking.enabled()
                and self._chat_active()
                and self.state.current not in (State.SLEEPING,)
                and not self._sleep_locked()
                and not self._guard_mode_active
                and not self._statue
                and not self._motor_estop.is_set()
                and not self._look_at_busy)

    def _chat_track_grab(self):
        """One frame -> (keypoints|None, width, height)."""
        media = getattr(self._reachy, "media", None)
        if media is None:
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        try:
            frame = media.get_frame()
        except Exception:
            _orch().log.debug("chat-track: get_frame failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        if frame is None or not hasattr(frame, "shape"):
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        h, w = frame.shape[:2]
        try:
            kps = self._wave_estimator().primary_keypoints(frame)
        except Exception:
            _orch().log.debug("chat-track: pose failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None, 0, 0
        self.note_person(kps is not None, vision_ok=True)
        return kps, w, h

    def _chat_track_actual_pose(self):
        """Live (body_yaw_deg, None, None) after a gesture, or None if unknown.

        Head euler is not in ``get_current_joint_positions``; unknown axes are
        left None so the tracker only resyncs when a comparable axis drifted.
        """
        r = self._reachy
        if r is None:
            return None
        getter = getattr(r, "get_current_joint_positions", None)
        if not callable(getter):
            return None
        try:
            got = getter()
            head = got[0] if isinstance(got, (tuple, list)) and got else None
            if head is None:
                return None
            body = math.degrees(float(head[0]))
            return (body, None, None)
        except Exception:
            return None

    def _camera_paused_for_chat(self) -> bool:
        """#208: REACHY_CHAT_CAMERA_PAUSE=1 and a chat is active."""
        from ..behaviours import chat_camera_pause
        return chat_camera_pause.enabled() and self._chat_active()

    @contextmanager
    def _chat_track_writer(self, timeout_s=0.0):
        # Lifecycle transitions and other Guardian claimants use this same lock.
        # Announce the pause before checking for an in-flight subconscious write.
        if not self._lifecycle_lock.acquire(blocking=False):
            yield False
            return
        try:
            if (self._look_at_busy or self._guard_motor_paused or self._guard_mode_active
                    or self._antenna_indicator_busy or self._motor_estop.is_set()
                    or self._stop.is_set() or self._statue or self._sleep_locked()
                    or self.state.current == State.SLEEPING):
                yield False
                return
            self._chat_track_busy = True
            try:
                yield self._wait_subconscious_motor_idle(timeout_s)
            finally:
                self._chat_track_busy = False
        finally:
            self._lifecycle_lock.release()

    def _chat_track_tick(self, now: float | None = None) -> str:
        from ..behaviours.chat_tracking import target_from_keypoints
        now = _orch().time.monotonic() if now is None else now
        if self._camera_paused_for_chat():
            self._tracker.pause(now)   # hold pose; no frame, no pose model
            return "camera-paused"
        if self._anim_handoff.motors_paused(now):
            kps, w, h = self._chat_track_grab()
            self._tracker.observe(target_from_keypoints(kps, w, h), now)
            return "paused"
        if self._subconscious_motor_busy.is_set():
            self._tracker.pause(now, actual=self._chat_track_actual_pose())
            return "busy"
        kps, w, h = self._chat_track_grab()
        with self._chat_track_writer() as acquired:
            if not acquired:
                self._tracker.pause(now, actual=self._chat_track_actual_pose())
                return "busy"
            cmd = self._tracker.step(target_from_keypoints(kps, w, h), now)
            if cmd is None:
                return "hold"
            self._chat_track_command(cmd)
            return cmd.reason

    TRACK_ORIENT_HOLD_S = 20.0

    def _chat_track_orient(self) -> None:
        """Wave: FIRST turn the torso to the waver (blocking, ~0.9 s), before
        the greeting gesture; head tracking keeps them in view in the chat."""
        from ..behaviours import chat_tracking
        if (not chat_tracking.enabled() or self._reachy is None
                or self._motor_estop.is_set()
                or self._sleep_locked()
                or self._statue
                or self._guard_mode_active or self._look_at_busy):
            return
        # Issue #54 — single writer: let an in-flight subconscious gesture
        # finish before the guardian's own torso move.
        with self._chat_track_writer(2.0) as acquired:
            if not acquired:
                return
            kps, w, h = self._wave_last_sample
            now = _orch().time.monotonic()
            cmd = self._tracker.orient(chat_tracking.target_from_keypoints(kps, w, h), now)
            if cmd is None:
                return
            # The chat may not report active for a moment: don't let the loop's
            # out-of-chat release swing the body straight back.
            self._track_hold_until = now + self.TRACK_ORIENT_HOLD_S
            self._chat_track_command(cmd)
            rest = cmd.duration - (_orch().time.monotonic() - now)
            if rest > 0:
                self._stop.wait(rest)

    def _chat_track_release(self) -> None:
        """Out of chat: if tracking left the robot turned, ease back."""
        if not self._tracker.engaged:
            return
        if _orch().time.monotonic() < self._track_hold_until:
            return
        # Issue #54 — another owner has the motors now (guard patrol,
        # look-at, sleep teardown, e-stop): forget the tracked pose instead of
        # issuing a second concurrent head/body goto. A gesture in flight
        # just defers the release to a later tick.
        if (self._guard_mode_active or self._look_at_busy
                or self._motor_estop.is_set()
                or self.state.current == State.SLEEPING
                or self._statue
                or self._sleep_locked()):
            self._tracker.reset()
            return
        with self._chat_track_writer() as acquired:
            if not acquired:
                return
            cmd = self._tracker.release()
            if cmd is not None:
                self._chat_track_command(cmd)

    def _chat_track_command(self, cmd) -> None:
        if (self._reachy is None or self._motor_estop.is_set()
                or self._statue or self._sleep_locked()
                or self.state.current == State.SLEEPING):
            return
        try:
            from reachy_mini.utils import create_head_pose  # type: ignore
            yaw = float(cmd.head_yaw)
            pitch = float(cmd.head_pitch)
            roll = 0.0
            try:
                from ..expression import think_cue
                off = think_cue.current_head_offset()
                if off is not None:
                    yaw += float(off.yaw_deg)
                    pitch += float(off.pitch_deg)
                    roll = float(off.roll_deg)
            except Exception:
                pass
            try:
                head = create_head_pose(yaw=yaw, pitch=pitch, roll=roll,
                                        degrees=True)
            except TypeError:
                head = create_head_pose(yaw=yaw, pitch=pitch, degrees=True)
            # Head-only correction: SDK body_yaw=None keeps the current yaw, so
            # the base servo is not re-targeted (motor-whine fix).
            body = (math.radians(cmd.body_yaw)
                    if getattr(cmd, "body_changed", True) else None)
            _orch().log.info("chat-track: %s -> body=%.1f%s head_yaw=%.1f pitch=%.1f",
                     cmd.reason, cmd.body_yaw, "" if body is not None else "(hold)",
                     cmd.head_yaw, cmd.head_pitch)
            # Head + optional body_yaw only. Never antennas — chat hold
            # is a once-off pose write; tracking must not poke XL330s.
            self._reachy.goto_target(head=head, body_yaw=body,
                                     duration=cmd.duration)
        except Exception:
            _orch().log.debug("chat-track: goto failed (non-fatal)", exc_info=True)

    def _wave_eligible(self) -> bool:
        """Awake-but-idle in Active mode with a camera, not self-engaged by
        active mode and not e-stopped."""
        return (self._reachy is not None
                and self._active_idle()
                and not self._active.active
                and not self._motor_estop.is_set()
                and not self._sleep_locked())

    def _wave_estimator(self):
        if self._wave_pose is None:
            from ..guard.pose import shared_estimator
            self._wave_pose = shared_estimator()
        return self._wave_pose

    @staticmethod
    def _tiny_grey(frame):
        """Cheap downsampled greyscale for the idle frame-diff (issue #84).

        Returns None when ``frame`` is not an array (existing tests feed
        ``object()``); the caller then runs pose instead of skipping.
        """
        from ..behaviours.wave_motion import preprocess
        return preprocess(frame)

    def _wave_motion_gate(self):
        gate = getattr(self, "_wave_motion", None)
        if gate is None:
            from ..behaviours.wave_motion import WaveMotionGate
            gate = WaveMotionGate()
            self._wave_motion = gate
        return gate

    def _wave_diff_thresh(self) -> float:
        try:
            from ..core import user_settings
            v = user_settings.get("wave_diff_thresh")
            if v is not None:
                return float(v)
        except Exception:
            pass
        return float(self.WAVE_DIFF_THRESH)

    def _wave_settle_s(self) -> float:
        from ..behaviours.wave_motion import settle_s
        return settle_s()

    def _wave_reseed_s(self) -> float:
        from ..behaviours.wave_motion import reseed_s
        return reseed_s()

    def _wave_on_view_change(self, now: float | None = None,
                             *, settle: bool = True) -> None:
        """Mode change or peek/torque-off: settle, then hard re-seed."""
        gate = self._wave_motion_gate()
        now = _orch().time.monotonic() if now is None else float(now)
        if settle:
            gate.begin_settle(now, self._wave_settle_s())
        else:
            gate.reset()
            gate.pending_reseed = True

    def _wave_note_stage1_diff(self, gate) -> None:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        frac = float(getattr(gate, "last_frac", 0.0) or 0.0)
        thresh = float(getattr(gate, "last_effective_thresh", 0.0)
                       or self._wave_diff_thresh())
        st["stage1_diff_sum"] = float(st.get("stage1_diff_sum", 0.0)) + frac
        st["stage1_diff_n"] = int(st.get("stage1_diff_n", 0)) + 1
        st["stage1_diff_max"] = max(float(st.get("stage1_diff_max", 0.0)), frac)
        st["stage1_thresh"] = thresh

    def _wave_has_motion(self, frame) -> bool:
        """True if stage-1 sees motion, or we cannot tell (opaque frame)."""
        return self._wave_motion_gate().has_motion(
            frame, thresh=self._wave_diff_thresh())

    def _bump_wave_stat(self, key: str, n: int = 1) -> None:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        st[key] = st.get(key, 0) + n

    def _wave_sleeping(self) -> bool:
        return _orch()._guardian_asleep(self)

    def _notify_wave_loop(self) -> None:
        ev = getattr(self, "_wave_mode_event", None)
        if ev is not None:
            ev.set()

    def _wave_wait_until_awake(self) -> None:
        """Park the wave loop in Sleep: no frames, no diff, no pose."""
        ev = getattr(self, "_wave_mode_event", None)
        while not self._stop.is_set() and self._wave_sleeping():
            if ev is None:
                self._stop.wait(30.0)
                continue
            ev.wait(timeout=30.0)
            ev.clear()

    def _wave_pace(self, interval: float) -> None:
        """Wait for the next tick, or until stop / a mode change."""
        if self._stop.is_set():
            return
        ev = getattr(self, "_wave_mode_event", None)
        if ev is None:
            self._stop.wait(interval)
            return
        ev.wait(timeout=interval)
        ev.clear()

    def _wave_grab_keypoints(self, now: float | None = None):
        """One camera frame -> primary person's COCO-17 keypoints (or None).

        Issue #84 Statue two-stage: stage 1 is a cheap motion pass (tiny
        grey + blur vs a slow background). Stage 2 (pose) runs only when
        stage 1 sees motion, or when the forced periodic check fires, so
        a slowly entering person is never missed forever. Sleep never
        grabs.

        Issue #93: after peek/torque-off or a mode change, stage 1 waits
        a short settle then hard re-seeds from the current frame. If it
        flags motion for ``wave_reseed_s`` and pose sees nobody, re-seed.
        """
        if self._wave_sleeping():
            return None
        reachy = self._reachy
        media = getattr(reachy, "media", None) if reachy is not None else None
        if media is None:
            self.note_person(False, vision_ok=False)
            return None
        try:
            frame = media.get_frame()
        except Exception:
            _orch().log.debug("wave-to-chat: get_frame failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None
        if frame is None:
            self.note_person(False, vision_ok=False)
            return None
        now = _orch().time.monotonic() if now is None else now
        tiny = self._tiny_grey(frame)
        motion = True
        gate = None
        if tiny is not None:
            self._bump_wave_stat("stage1_ticks")
            gate = self._wave_motion_gate()
            motion = gate.has_motion_tiny(
                tiny, thresh=self._wave_diff_thresh(), now=now)
            self._wave_note_stage1_diff(gate)
            if motion:
                self._bump_wave_stat("stage1_motion")
        last_pose = getattr(self, "_wave_last_pose_ts", 0.0)
        if last_pose <= 0:
            self._wave_last_pose_ts = now
            last_pose = now
        forced = (now - last_pose) >= self.WAVE_FORCE_POSE_S
        if tiny is not None and not motion and not forced:
            self._bump_wave_stat("diff_skips")
            if gate is not None:
                gate.note_still()
            shape = getattr(frame, "shape", None)
            if shape is not None and len(shape) >= 2:
                self._wave_last_sample = (None, shape[1], shape[0])
            return None
        try:
            kps = self._wave_estimator().primary_keypoints(frame)
        except Exception:
            _orch().log.debug("wave-to-chat: pose failed", exc_info=True)
            self.note_person(False, vision_ok=False)
            return None
        self.note_person(kps is not None, vision_ok=True, now=now)
        self._wave_last_pose_ts = now
        self._bump_wave_stat("pose_runs")
        if gate is not None and motion:
            if kps is None:
                gate.reseed_if_stuck(
                    now, person=False, duration_s=self._wave_reseed_s())
            else:
                gate.reseed_if_stuck(now, person=True)
        shape = getattr(frame, "shape", None)
        if shape is not None and len(shape) >= 2:
            self._wave_last_sample = (kps, shape[1], shape[0])
        return kps

    def _wave_tick(self, now: float | None = None) -> str:
        """One wave-to-chat step; returns the controller outcome."""
        from ..behaviours import wave_to_chat
        now = _orch().time.monotonic() if now is None else now
        if self._wave_sleeping():
            # Sleep: audio-only wake. No grab, no frame-diff, no pose.
            return _orch().INELIGIBLE
        cfg = wave_to_chat.config()
        self._wave.set_min_waves(cfg.min_waves)
        if not cfg.enabled:
            return self._wave.on_pose(None, now, enabled=False, eligible=False,
                                      cooldown_s=cfg.cooldown_s, actions=None)
        if not self._wave_eligible():
            return self._wave.on_pose(None, now, enabled=True, eligible=False,
                                      cooldown_s=cfg.cooldown_s, actions=None)
        kps = self._wave_grab_keypoints(now=now)
        try:
            self.publish_wave_stats()
        except Exception:
            _orch().log.debug("wave stats publish failed", exc_info=True)
        was_raised = self._wave.detector.hand_raised
        out = self._wave.on_pose(
            kps, now, enabled=True, eligible=True, cooldown_s=cfg.cooldown_s,
            actions=_orch().WaveActions(greet=self._enqueue_wave_back_desire,
                                start_chat=self._wave_start_chat))
        self._wave_note_sample(kps, was_raised, now)
        return out

    # ---- wave-loop heartbeat (observability) ------------------------------

    def _wave_stats_reset(self) -> None:
        self._wave_stats = {"ticks": 0, "eligible": 0, "person": 0,
                            "shoulders": 0, "raised": 0,
                            "pose_runs": 0, "diff_skips": 0,
                            "stage1_ticks": 0, "stage1_motion": 0,
                            "stage1_diff_sum": 0.0, "stage1_diff_n": 0,
                            "stage1_diff_max": 0.0, "stage1_thresh": 0.0}
        self._wave_stats_ts = _orch().time.monotonic()

    def wave_dash_snapshot(self) -> dict[str, Any]:
        """Numbers-only stage-1 snapshot for /debug/camera_dash (#103)."""
        st = getattr(self, "_wave_stats", None) or {}
        ticks = int(st.get("stage1_ticks", 0) or 0)
        motion = int(st.get("stage1_motion", 0) or 0)
        pose_runs = int(st.get("pose_runs", 0) or 0)
        skips = int(st.get("diff_skips", 0) or 0)
        total = pose_runs + skips
        n = int(st.get("stage1_diff_n", 0) or 0)
        diff_mean = (float(st.get("stage1_diff_sum", 0.0)) / n) if n else 0.0
        gate = getattr(self, "_wave_motion", None)
        settle = None
        reseed = None
        if gate is not None:
            try:
                settle = bool(gate.settling())
            except Exception:
                settle = bool(getattr(gate, "last_settling", False))
            reseed = bool(getattr(gate, "pending_reseed", False))
        return {
            "stage1_ticks": ticks,
            "stage1_motion": motion,
            "pose_runs": pose_runs,
            "diff_skips": skips,
            "skip_pct": round(100.0 * skips / total, 1) if total else 0.0,
            "stage1_diff_mean": round(diff_mean, 3),
            "stage1_diff_max": round(float(st.get("stage1_diff_max", 0.0) or 0.0), 3),
            "stage1_thresh": round(float(st.get("stage1_thresh", 0.0) or 0.0), 3),
            "settle": settle,
            "reseed": reseed,
        }

    def publish_wave_stats(self) -> None:
        """Write the in-process snapshot to the wave-stats file (no secrets)."""
        from ..core.state_paths import persistent_path
        path = persistent_path("REACHY_WAVE_STATS_FILE", "wave-stats.json")
        payload = self.wave_dash_snapshot()
        tmp = path.with_name(path.name + f".tmp.{_orch().os.getpid()}")
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")
            _orch().os.replace(tmp, path)
        except Exception:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass
            _orch().log.debug("publish wave stats failed (non-fatal)", exc_info=True)

    def _wave_note_sample(self, kps, was_raised: bool,
                          now: float | None = None) -> None:
        now = _orch().time.monotonic() if now is None else now
        self._wave_person_seen = kps is not None
        if kps is not None:
            self._wave_person_seen_ts = now
        if self._wave.detector.hand_raised:
            self._wave_burst_until = now + self.WAVE_BURST_HOLD_S
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return
        st["eligible"] += 1
        if kps is not None:
            st["person"] += 1
            try:
                ok = [len(kps[i]) >= 3 and float(kps[i][2]) >= 0.4 for i in (5, 6)]
                if any(ok):
                    st["shoulders"] += 1
            except Exception:
                pass
        raised = self._wave.detector.hand_raised
        if raised:
            st["raised"] += 1
            if not was_raised:
                _orch().log.info("wave-to-chat: hand raised — sampling fast for a wave")

    def _wave_heartbeat(self, now: float | None = None) -> bool:
        st = getattr(self, "_wave_stats", None)
        if st is None:
            return False
        now = _orch().time.monotonic() if now is None else now
        st["ticks"] += 1
        if now - self._wave_stats_ts < self.WAVE_HEARTBEAT_S:
            return False
        armed = None
        try:
            armed = self._listener.is_armed() if self._listener is not None else None
        except Exception:
            pass
        n = int(st.get("stage1_diff_n", 0) or 0)
        diff_mean = (float(st.get("stage1_diff_sum", 0.0)) / n) if n else 0.0
        diff_max = float(st.get("stage1_diff_max", 0.0) or 0.0)
        thresh = float(st.get("stage1_thresh", 0.0) or self._wave_diff_thresh())
        _orch().log.info("wave-to-chat heartbeat: %ds ticks=%d eligible=%d person=%d "
                 "shoulders=%d hand-raised=%d pose_runs=%d diff_skips=%d "
                 "stage1_ticks=%d stage1_motion=%d "
                 "stage1_diff_mean=%.4f stage1_diff_max=%.4f "
                 "stage1_thresh=%.4f | statue=%s chat=%s wake_armed=%s",
                 int(now - self._wave_stats_ts), st["ticks"], st["eligible"],
                 st["person"], st["shoulders"], st["raised"],
                 st.get("pose_runs", 0), st.get("diff_skips", 0),
                 st.get("stage1_ticks", 0), st.get("stage1_motion", 0),
                 diff_mean, diff_max, thresh,
                 self._statue, self._chat_active(), armed)
        try:
            self.publish_wave_stats()
        except Exception:
            _orch().log.debug("wave stats publish failed", exc_info=True)
        self._wave_stats_reset()
        return True

    # Wave-back body sequence: two big, clearly visible greeting emotions
    # back to back, starting immediately (live feedback: one welcoming1
    # at 0.7 was too subtle to read as "it saw me").
    WAVE_BACK_PRIMITIVES = ["enthusiastic1", "welcoming1"]

    # Spoken hello: subconscious announce TTS is master-gated OFF by default
    # (WIP voice mismatch), so the hello comes from the chat agent itself — a
    # user-role conv-inject line once the new session is live.
    WAVE_HELLO_TIMEOUT_S = 30.0

    WAVE_HELLO_PROMPT = (
        "(Someone just waved at you to start a conversation. Greet them warmly "
        "in one short sentence, then ask what they would like to talk about.)"
    )

    def _enqueue_wave_back_desire(self) -> None:
        """Wave back: an energetic greet sequence plus the persona's greeting line in its own voice (same
        text/voice source as the wake greet; spoken only when the announce TTS
        gate is on — the chat agent's hello covers the default-off case)."""
        try:
            p = _orch().current_persona()
        except Exception:
            _orch().log.debug("current_persona() failed; generic wave greeting", exc_info=True)
            p = None
        text = (p.greeting if p and getattr(p, "greeting", None)
                else _orch()._next_wake_greeting())
        voice = p.voice if p else None
        # Issue #54 — out of a Statue rest the motors are torque-off: bring
        # them up (bounded) BEFORE the torso-orient write, which would
        # otherwise land on limp motors.
        try:
            self._ensure_motors_energized("wave", timeout_s=6.0)
        except Exception:
            _orch().log.debug("wave: energise failed (non-fatal)", exc_info=True)
        try:
            self._chat_track_orient()
        except Exception:
            _orch().log.debug("chat-track: orient failed (non-fatal)", exc_info=True)
        _orch().log.info("wave-to-chat: enqueue wave-back greeting (%s)",
                 "+".join(self.WAVE_BACK_PRIMITIVES))
        self.queue.enqueue(MotionDesire(
            source="reaction", intent="greet", prosody="energetic",
            intensity=1.0, duration_hint_s=4.0,
            primitives=list(self.WAVE_BACK_PRIMITIVES),
            announce_text=text, announce_voice=voice,
        ))

    def _wave_start_chat(self) -> None:
        """Enter chat from IDLE — the wake-word IDLE re-summon path, minus the
        persona switch (no wake-word was said) and minus the spoken greet
        (the wave-back desire already carries it)."""
        if self._sleep_locked():
            self._note_sleep_lock_block("wave")
            return
        # Issue #54 — serialise with sleep()/wake(): a wave landing while a
        # sleep() tears down must not start a chat on a sleeping robot.
        with self._lifecycle_lock:
            if (not self._conversation_allowed()
                    or self.state.current != State.IDLE
                    or self._motor_estop.is_set()
                    or self._sleep_locked()
                    or self._chat_active()):
                _orch().log.info("wave-to-chat: chat not allowed now — skipped")
                return
            self._wave_start_chat_locked()

    def _wave_start_chat_locked(self) -> None:
        self._idle.reset()
        # Like a wake-word chat summon: force the speaker back up even when
        # the SFX mute-all latch holds it at 0% (otherwise the chat is mute).
        try:
            self._restore_volume_on_wake(force=True)
        except Exception:
            _orch().log.debug("wave-to-chat volume restore failed (non-fatal)", exc_info=True)
        started_at = _orch().time.time()
        self._start_conversation(reason="wave")
        # A wave after a noise wake keeps origin noise and does not reset
        # the short return-to-sleep clock. A later real chat turn does.
        if not self._chat_active():
            return
        _orch().mode_history.wake("wave")
        if self.WAVE_HELLO_TIMEOUT_S <= 0:
            self._wave_spoken_hello(started_at, timeout_s=0.0)
        else:
            _orch().threading.Thread(target=self._wave_spoken_hello, args=(started_at,),
                             name="guardian-wave-hello", daemon=True).start()

    def _wave_spoken_hello(self, started_at: float,
                           timeout_s: float | None = None) -> bool:
        """Have the chat agent say hello: wait (up to ``timeout_s``) for the
        new session's conv-alive heartbeat, then inject a user-role prompt so
        the agent greets in its own voice. Returns True iff injected."""
        from ..agents import completion_handler as ch
        timeout_s = self.WAVE_HELLO_TIMEOUT_S if timeout_s is None else timeout_s
        deadline = _orch().time.monotonic() + max(0.0, timeout_s)
        while True:
            if self._stop.is_set() or not self._chat_active():
                _orch().log.info("wave-to-chat: chat ended before the hello — skipped")
                return False
            try:
                alive = ch.CONV_ALIVE_FILE.stat().st_mtime >= started_at - 1.0
            except OSError:
                alive = False
            if alive:
                try:
                    ch._inject_into_live_conv(self.WAVE_HELLO_PROMPT, role="user")
                    _orch().log.info("wave-to-chat: asked the chat agent to say hello")
                    return True
                except Exception:
                    _orch().log.warning("wave-to-chat: hello inject failed", exc_info=True)
                    return False
            if _orch().time.monotonic() >= deadline:
                _orch().log.warning("wave-to-chat: chat session not live after %.0fs — "
                            "no spoken hello", timeout_s)
                return False
            self._stop.wait(0.25)

    def _active_track_to_center(self, horiz_offset: float | None, vert_offset: float | None = None) -> None:
        """When a person/face is seen off-center (from active-mode webcam detection),
        issue small proportional body/torso yaw (to center horizontally) + head pitch
        (forward/backward tilt/nod to match face vertically in frame) using the pure helpers.

        horiz_offset: -1 left ... +1 right  → body_yaw (torso pan)
        vert_offset:  -1 top  ... +1 bottom → head pitch (prefers 'face' label for vertical face centering)

        This is forward/back pitch (nod to look up/down at face height), **not** side-to-side roll or head yaw.

        Writes activity marker (announce_marker module) on meaningful correction
        so realtime WS + webui topbar/audit can show it.
        """
        if self._reachy is None:
            return
        if horiz_offset is None and vert_offset is None:
            return

        dur = 0.35
        target_yaw = _orch()._yaw_delta(horiz_offset)
        target_pitch = _orch()._pitch_delta(vert_offset)

        # Motor-whine fix: the helpers' 0.02 offset deadband still let through
        # ~0.25 deg yaw / ~0.14 deg pitch corrections every tick (detection
        # jitter). Only act on a step >= REACHY_MOTOR_DEADBAND_DEG (0.5 deg).
        from ..core import setpoint_filter as _spf
        _db = _spf.deadband_deg()
        did_yaw = abs(math.degrees(target_yaw)) >= max(_db, 0.06)
        did_pitch = abs(target_pitch) >= max(_db, 0.1)
        if not did_yaw and not did_pitch:
            return

        # update our running targets (for incremental)
        if getattr(self, "_active_target_yaw", None) is None:
            self._active_target_yaw = 0.0
        if getattr(self, "_active_target_pitch", None) is None:
            self._active_target_pitch = 0.0
        if did_yaw:
            self._active_target_yaw = max(-0.85, min(0.85, self._active_target_yaw + target_yaw))
        if did_pitch:
            self._active_target_pitch = max(-12.0, min(12.0, self._active_target_pitch + target_pitch))
        # Keep both a margin inside the SDK limits (no-op at today's ranges).
        _safe = _spf.clamp_away_from_limits(math.degrees(self._active_target_yaw),
                                            math.degrees(self._active_target_yaw),
                                            self._active_target_pitch)
        if _safe.clamped:
            self._active_target_yaw = math.radians(_safe.body_yaw)
            self._active_target_pitch = _safe.head_pitch

        # Build head pose *first* (with correct pitch) so we only claim+command what we can perform
        head_pose = None
        if did_pitch:
            try:
                from reachy_mini.utils import create_head_pose  # type: ignore
                head_pose = create_head_pose(pitch=float(self._active_target_pitch), yaw=0.0, degrees=True)
            except Exception:
                _orch().log.debug("create_head_pose unavailable for active face tilt (non-fatal)")
                head_pose = None   # NO wrong 0-pitch fallback; only correct pitch or None

        log_parts = []
        if did_yaw:
            log_parts.append(f"yaw={self._active_target_yaw:.2f}")
        if did_pitch and head_pose is not None:
            log_parts.append(f"pitch={self._active_target_pitch:.1f}°")
        _orch().log.info("active-mode: centering on person/face (horiz=%.2f vert=%.2f) -> %s  # head_pitch = forward/back tilt",
                 horiz_offset or 0.0, vert_offset or 0.0, ", ".join(log_parts))

        # write audit marker ONLY for commands we will actually issue (so pure-pitch + no module does not claim pitch)
        try:
            from ..core.announce_marker import write_announce_marker
            msg = f"active-mode: centering person (horiz={horiz_offset or 0:.2f} vert={vert_offset or 0:.2f})"
            if did_yaw:
                msg += f" yaw={self._active_target_yaw:.2f}"
            if did_pitch and head_pose is not None:
                msg += f" head_pitch(forward/back)={self._active_target_pitch:.1f}°"
            write_announce_marker(msg)
        except Exception:
            pass  # best effort, never break tracking

        # issue commands (best effort)
        # Pure pitch case will issue head=pose if we built it; no silent drop
        try:
            if did_yaw:
                sety = getattr(self._reachy, "set_target_body_yaw", None)
                if callable(sety):
                    sety(self._active_target_yaw)

            kw = {}
            if head_pose is not None:
                kw["head"] = head_pose
            if did_yaw:
                kw["body_yaw"] = self._active_target_yaw

            if kw:
                # Pitch-only: body_yaw=None keeps the torso (SDK default 0.0
                # re-centred it — issue #54).
                kw.setdefault("body_yaw", None)
                self._reachy.goto_target(**kw, duration=dur)
            elif did_pitch and head_pose is not None:
                self._reachy.goto_target(head=head_pose, duration=dur,
                                         body_yaw=None)
        except Exception:
            _orch().log.debug("active-mode face/torso goto failed (non-fatal)", exc_info=True)

    def _persist_active_detection(self, jpeg: bytes | None, yaw_delta: float, pitch_delta: float, has_person: bool, has_face: bool) -> None:
        """Persist last relevant active detection image + deltas for webui vector component.
        Best-effort; never affect tracking.
        """
        try:
            from ..core.ephemeral_paths import path_for
            img_p = path_for("active_last_detection_jpg")
            meta_p = path_for("active_last_detection_json")
            if jpeg:
                img_p.write_bytes(jpeg)
            d = {
                "ts": _orch().time.time(),
                "yaw_delta": float(yaw_delta or 0.0),
                "pitch_delta": float(pitch_delta or 0.0),
                "has_person": bool(has_person),
                "has_face": bool(has_face),
            }
            meta_p.write_text(json.dumps(d))
        except Exception:
            _orch().log.debug("persist active detection failed (non-fatal)", exc_info=True)

    def _persist_from_res(self, res: dict, jpeg: bytes | None) -> None:
        """Extract offsets/has/deltas from grab res and persist. Called from active loop on seen."""
        if not res or not res.get("present"):
            return
        horiz = res.get("center_offset")
        vert = res.get("vertical_offset")
        yaw_d = _orch()._yaw_delta(horiz) if horiz is not None else 0.0
        pitch_d = _orch()._pitch_delta(vert) if vert is not None else 0.0
        has_p = bool(res.get("has_person")) if isinstance(res, dict) else (horiz is not None)
        has_f = bool(res.get("has_face")) if isinstance(res, dict) else (vert is not None)
        self._persist_active_detection(jpeg, yaw_d, pitch_d, has_p, has_f)

    def _active_grab_and_detect_person(self) -> dict:
        """Grab one camera frame off the shared connection.
        Returns dict with present, jpeg, center_offset (horiz for torso yaw), vertical_offset (face y for head pitch),
        bbox, face_bbox etc.
        Uses fast prelim (Haar) pass. Time-bounded worker.
        center_offset: normalized (-1 left ... +1 right) for base/torso pan
        vertical_offset: normalized (-1 top ... +1 bottom); prefers explicit "face" label for head pitch (forward/back tilt)
        """
        reachy = self._reachy
        if reachy is None:
            return {"present": False, "center_offset": None, "vertical_offset": None, "has_person": False, "has_face": False}
        result = {"present": False, "center_offset": None, "bbox": None, "vertical_offset": None, "has_person": False, "has_face": False}

        def _work() -> None:
            try:
                frame = reachy.media.get_frame()
                if frame is None:
                    return
                detector = self._wake_person_detector or _orch()._get_guard_detector()
                # Prelim detection: use fast Haar pass (deep_scan=False) to
                # quickly determine presence without paying full YOLO cost every tick.
                # This speeds up preliminary reaction in active mode.
                dets = detector.detect(frame, deep_scan=False)
                result["present"] = _orch()._detections_have_person(dets)
                # Use pure helper (TDD-shipped) for horiz + face-preferring vert offsets.
                try:
                    fw = frame.shape[1] if hasattr(frame, "shape") and len(getattr(frame, "shape", [])) > 1 else 640
                    fh = frame.shape[0] if hasattr(frame, "shape") and len(getattr(frame, "shape", [])) > 0 else 480
                    h, v = _orch()._compute_person_offsets(dets, fw, fh)
                    if h is not None:
                        result["center_offset"] = h
                        result["has_person"] = True
                    if v is not None:
                        result["vertical_offset"] = v
                    # keep bbox for jpeg/deep pass consumers (best effort)
                    if result["present"] and dets:
                        person_like = [d for d in dets if getattr(d, "label", "").lower() in ("person", "face", "body")] or list(dets)
                        if person_like:
                            best = max(person_like, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
                            x, y, bw, bh = getattr(best, "bbox", (0, 0, 1, 1))
                            result["bbox"] = (int(x), int(y), int(bw), int(bh))
                        faces = [d for d in dets if getattr(d, "label", "").lower() == "face"]
                        if faces:
                            bestf = max(faces, key=lambda d: (getattr(d, "bbox", (0,0,0,0))[2] or 0) * (getattr(d, "bbox", (0,0,0,0))[3] or 0))
                            fx, fy, fbw, fbh = getattr(bestf, "bbox", (0, 0, 1, 1))
                            result["face_bbox"] = (int(fx), int(fy), int(fbw), int(fbh))
                            result["has_face"] = True
                except Exception:
                    pass
                # Stash a jpeg for potential second-stage LLM + slack if person seen.
                if result.get("present"):
                    try:
                        import cv2
                        ok, buf = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), 85])
                        if ok:
                            result["jpeg"] = buf.tobytes()
                    except Exception:
                        pass
            except Exception:
                _orch().log.debug("active-mode person-detect raised (non-fatal)",
                          exc_info=True)

        w = _orch().threading.Thread(target=_work, name="active-mode-person-detect",
                             daemon=True)
        w.start()
        w.join(timeout=_orch()._wake_person_budget_s())
        return result  # dict with present + optional jpeg for stage 2

    def _handle_active_person_prelim_and_deep(self, jpeg: bytes | None) -> None:
        """Two-stage for active mode person detection (user request):
        1. Prelim: on first person after noise breach, play shock/surprised animation immediately (fast path).
        2. Deep: use Vision LLM (if configured) to analyze unique features of person(s), then TTS announce + Slack post with image.

        Prelim is cheap Haar-based. LLM is best-effort and off the presence hot path.
        """
        if not getattr(self, '_active_had_prelim', False):
            self._active_had_prelim = True
            # Stage 1: preliminary reaction (shock)
            try:
                self.queue.enqueue(MotionDesire(
                    source="reaction",
                    intent="alert",
                    prosody="energetic",
                    intensity=0.8,
                    duration_hint_s=1.5,
                    interruptible=True,
                    primitives=["surprised1"],  # shock / surprised for prelim detection
                ))
                _orch().log.info("active-mode: prelim shock animation on person detection")
            except Exception:
                _orch().log.debug("active-mode prelim anim failed (non-fatal)", exc_info=True)

            # Also keep the dance if configured (can be second expressive stage)
            try:
                actions = self._active_actions()
                from ..behaviours import active_mode as am
                if am.dance_on_person_detection():
                    actions.play_dance()
            except Exception:
                pass

            # Stage 2: LLM analysis (once per engage) for unique features desc
            # then TTS + Slack with image.
            if jpeg:
                try:
                    client = _orch()._get_guard_vision_llm()
                    if client is None or not client.is_configured():
                        self._enqueue_announce_desire("I see someone here.", reason="active")
                        self._try_post_active_slack(jpeg, labels=["person"], desc="someone detected in active mode")
                    else:
                        verdict = client.verify(jpeg)
                        if verdict:
                            desc = (verdict.description or "a person").strip()
                            labels = verdict.labels or ["person"]
                            text = f"I see {desc}."
                            self._enqueue_announce_desire(text, reason="active-llm")
                            self._try_post_active_slack(jpeg, labels=labels, desc=desc)
                        else:
                            self._enqueue_announce_desire("I see someone here.", reason="active")
                            self._try_post_active_slack(jpeg, labels=["person"], desc="person detected")
                except Exception:
                    _orch().log.debug("active-mode deep LLM stage failed (non-fatal)", exc_info=True)
