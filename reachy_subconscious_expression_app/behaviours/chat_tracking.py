"""Chat person tracking (issues #50 / #95): keep facing the person during a chat.

Pure controller, no motors and no camera. The guardian feeds it the primary
person's COCO-17 keypoints (the wave-to-chat pose model) at ~1-2 Hz and sends
the returned :class:`TrackCommand` with ``goto_target``.

* Aim point: the face (nose/eyes/ears) when visible, else a point above the
  shoulders, else the mean of the confident keypoints.
* Gaze is kept in the world frame (``create_head_pose(yaw=)`` is
  T_world_head; +yaw = left). Horizontal error is split torso-first
  (issue #95): large yaw goes to body yaw; the head only does fine
  aim inside a configurable band, and takes the remainder only when
  body yaw is at its limit. When the torso catches up, the head
  re-centres toward 0 relative to the torso while the world gaze
  stays on the person. Pitch stays on the head.
* Deadband, a proportional gain < 1 (no overshoot when the next frame
  re-measures the error) and per-tick rate limits for smoothing.
* Clamped to the SDK / URDF limits (``subconscious/sdk_limits``) plus a
  conservative ``MAX_BODY_DEG``. Head remainder uses the SDK head-yaw
  / body-head delta limit, not the fine band.
* Target lost for ``LOST_TIMEOUT_S``: ease back to neutral (body 0, head
  forward), then go quiet.

* Motor hygiene (motor-whine fix, ``core/setpoint_filter``): the measured
  aim point is low-passed in the WORLD frame (EMA; our own motion does not
  lag it), a tracking command is sent at most every
  ``REACHY_TRACK_MIN_INTERVAL_S`` (default 0.5 s) and only when it moves an
  axis by >= ``REACHY_MOTOR_DEADBAND_DEG`` (default 0.5 deg); the body yaw is
  only re-commanded when it actually changes (``TrackCommand.body_changed``),
  and every command is kept ``REACHY_JOINT_LIMIT_MARGIN_DEG`` inside the SDK
  limits. Torso engage/disengage has hysteresis so the base does not hunt
  around the fine-band edge.

Knobs (user setting > env > default): ``track_fine_band_deg`` /
``REACHY_TRACK_FINE_BAND_DEG`` (20°), ``track_torso_share`` /
``REACHY_TRACK_TORSO_SHARE`` (1.0), ``track_torso_speed_deg`` /
``REACHY_TRACK_TORSO_SPEED_DEG`` (12°/tick), ``track_head_recenter_deg`` /
``REACHY_TRACK_HEAD_RECENTER_DEG`` (8°/tick). Hysteresis is env-only
(``REACHY_TRACK_TORSO_HYSTERESIS_DEG``, default 2°).

Config (env): ``REACHY_CHAT_TRACKING`` (default on; ``0`` disables),
``REACHY_CAMERA_HFOV_DEG`` / ``REACHY_CAMERA_VFOV_DEG``, plus the
``core/setpoint_filter`` knobs above.
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Optional, Sequence

from ..core import setpoint_filter as spf
from ..subconscious import sdk_limits

ENABLE_ENV = "REACHY_CHAT_TRACKING"

FINE_BAND_ENV = "REACHY_TRACK_FINE_BAND_DEG"
TORSO_SHARE_ENV = "REACHY_TRACK_TORSO_SHARE"
TORSO_SPEED_ENV = "REACHY_TRACK_TORSO_SPEED_DEG"
HEAD_RECENTER_ENV = "REACHY_TRACK_HEAD_RECENTER_DEG"
HYSTERESIS_ENV = "REACHY_TRACK_TORSO_HYSTERESIS_DEG"

SETTING_FINE_BAND = "track_fine_band_deg"
SETTING_TORSO_SHARE = "track_torso_share"
SETTING_TORSO_SPEED = "track_torso_speed_deg"
SETTING_HEAD_RECENTER = "track_head_recenter_deg"

DEFAULT_HYSTERESIS_DEG = 2.0
DEFAULT_TORSO_SHARE = 1.0
DEFAULT_TORSO_SPEED_DEG = 12.0
DEFAULT_HEAD_RECENTER_DEG = 8.0

FACE_IDX = (0, 1, 2, 3, 4)          # nose, eyes, ears
SHOULDERS = (5, 6)
KP_CONF = 0.35


def enabled() -> bool:
    return (os.environ.get(ENABLE_ENV, "1").strip().lower()
            not in ("0", "false", "no", "off"))


def _fov(env: str, default: float) -> float:
    try:
        return float(os.environ.get(env, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Target:
    nx: float   # -1 left .. +1 right of the image centre
    ny: float   # -1 top  .. +1 bottom
    kind: str   # "face" | "body" | "points"


@dataclass(frozen=True)
class TrackCommand:
    body_yaw: float     # degrees, +left
    head_yaw: float     # degrees, world-frame look yaw, +left
    head_pitch: float   # degrees, +down
    duration: float
    reason: str
    # False when the body yaw did not move (>= deadband) since the last sent
    # command: the guardian then leaves body_yaw out (SDK ``None`` = keep), so
    # the base servo is not re-targeted for a head-only correction.
    body_changed: bool = True


def target_from_keypoints(kps: Optional[Sequence[Sequence[float]]],
                          width: float, height: float) -> Optional[Target]:
    """COCO-17 ``(x, y, conf)`` pixels -> normalised aim point, or None."""
    if not kps or width <= 0 or height <= 0:
        return None

    def pts(idx):
        return [(k[0], k[1]) for i, k in enumerate(kps)
                if i in idx and len(k) >= 3 and k[2] >= KP_CONF]

    kind = "face"
    p = pts(FACE_IDX)
    if p:
        x = sum(a for a, _ in p) / len(p)
        y = sum(b for _, b in p) / len(p)
    else:
        sh = pts(SHOULDERS)
        if len(sh) == 2:
            kind = "body"
            x = (sh[0][0] + sh[1][0]) / 2
            sw = abs(sh[0][0] - sh[1][0])
            y = (sh[0][1] + sh[1][1]) / 2 - 0.6 * sw    # roughly face height
        else:
            p = pts(range(len(kps)))
            if not p:
                return None
            kind = "points"
            x = sum(a for a, _ in p) / len(p)
            y = min(b for _, b in p)                     # top-most point
    nx = max(-1.0, min(1.0, (x - width / 2) / (width / 2)))
    ny = max(-1.0, min(1.0, (y - height / 2) / (height / 2)))
    return Target(nx, ny, kind)


def _clip(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _step(cur: float, goal: float, max_step: float) -> float:
    d = goal - cur
    return cur + _clip(d, -max_step, max_step)


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(raw)
    except (TypeError, ValueError):
        return default
    if v != v or v in (float("inf"), float("-inf")):
        return default
    return lo if v < lo else hi if v > hi else v


def _setting_float(key: str) -> Optional[float]:
    try:
        from ..core import user_settings
        v = user_settings.get(key)
        if v is not None:
            return float(v)
    except Exception:
        return None
    return None


def resolve_knob(setting_key: str, env_name: str, default: float,
                 lo: float, hi: float) -> float:
    """User setting (if set) wins, then env, then ``default``. Clamped."""
    v = _setting_float(setting_key)
    if v is not None:
        return lo if v < lo else hi if v > hi else v
    return _env_float(env_name, default, lo, hi)


def head_limit_deg(margin: Optional[float] = None) -> float:
    """Max |world head yaw − body yaw| from the SDK/URDF limits, minus margin."""
    m = spf.limit_margin_deg() if margin is None else max(0.0, float(margin))
    return max(0.0, min(sdk_limits.HEAD_YAW_MAX,
                        sdk_limits.BODY_HEAD_YAW_DELTA_MAX) - m)


def body_limit_deg(soft: float, margin: Optional[float] = None) -> float:
    """Tracking body-yaw cap: the conservative soft limit, inside the SDK."""
    m = spf.limit_margin_deg() if margin is None else max(0.0, float(margin))
    sdk = max(0.0, sdk_limits.BODY_YAW_MAX - m)
    return min(abs(float(soft)), sdk)


@dataclass(frozen=True)
class YawSplit:
    body: float
    gaze: float
    engaged: bool
    saturated: bool


def split_yaw_error(
    yaw_err: float,
    body: float,
    gaze: float,
    engaged: bool,
    *,
    fine_band: float,
    hysteresis: float,
    torso_share: float,
    torso_speed: float,
    head_step: float,
    recenter_rate: float,
    body_limit: float,
    head_limit: float,
    gain: float,
    deadband: float,
) -> YawSplit:
    """Split a horizontal look error: torso first, head for fine / remainder.

    ``gaze`` and the returned gaze are world-frame look yaw (degrees, +left).
    ``body`` is torso yaw. Neck-relative head yaw is ``gaze - body``.
    """
    if abs(yaw_err) >= deadband:
        desired = gaze + gain * yaw_err
    else:
        desired = gaze
    desired = _clip(desired, -(body_limit + head_limit),
                    body_limit + head_limit)
    offset = desired - body
    on = fine_band + hysteresis
    need_body = abs(yaw_err) > on or abs(offset) > on
    quiet = abs(yaw_err) <= fine_band and abs(offset) <= fine_band
    on_target = abs(gaze - desired) <= max(deadband, 1.0)
    # Catch-up: already looking at the person, but the neck is still
    # carrying leftover yaw from a saturated (or overshot) torso. Keep
    # the body engaged until the head is near 0 relative to the torso.
    catching_up = on_target and abs(gaze - body) > max(hysteresis, 2.0)
    if engaged:
        if quiet and not catching_up:
            engaged = False
    elif need_body:
        engaged = True

    def _saturated(b: float, off: float) -> bool:
        return ((off > 1e-9 and b >= body_limit - 1e-9)
                or (off < -1e-9 and b <= -body_limit + 1e-9))

    if not engaged:
        gaze_goal = _clip(desired, body - fine_band, body + fine_band)
        return YawSplit(body, _step(gaze, gaze_goal, head_step),
                        False, _saturated(body, offset))

    if _saturated(body, offset):
        new_body = _clip(body, -body_limit, body_limit)
        gaze_goal = _clip(desired, new_body - head_limit, new_body + head_limit)
        return YawSplit(new_body, _step(gaze, gaze_goal, head_step), True, True)

    share = _clip(torso_share, 0.0, 1.0)
    head_leave = min(fine_band, abs(offset) * (1.0 - share))
    body_goal = desired - math.copysign(head_leave, offset) if offset else desired
    body_goal = _clip(body_goal, -body_limit, body_limit)
    speed = recenter_rate if catching_up else torso_speed
    new_body = _clip(_step(body, body_goal, speed), -body_limit, body_limit)
    now_sat = _saturated(new_body, offset)

    if catching_up:
        new_gaze = _clip(desired, new_body - head_limit, new_body + head_limit)
        return YawSplit(new_body, new_gaze, True, now_sat)

    if now_sat:
        gaze_goal = _clip(desired, new_body - head_limit, new_body + head_limit)
        return YawSplit(new_body, _step(gaze, gaze_goal, head_step), True, True)

    # Large camera error: keep the head on the torso while the body turns.
    # A small residual inside the fine band may sit on the head.
    if abs(yaw_err) > fine_band:
        gaze_goal = new_body
    else:
        gaze_goal = _clip(desired, new_body - fine_band, new_body + fine_band)
    new_gaze = _clip(_step(gaze, gaze_goal, head_step),
                     new_body - fine_band, new_body + fine_band)
    return YawSplit(new_body, new_gaze, True, False)


class ChatTracker:
    HFOV_DEG = 70.0
    VFOV_DEG = 50.0
    YAW_DEADBAND_DEG = 4.0
    PITCH_DEADBAND_DEG = 3.0
    GAIN = 0.6
    MAX_YAW_STEP_DEG = 18.0
    MAX_PITCH_STEP_DEG = 8.0
    HEAD_FINE_DEG = 20.0
    HYSTERESIS_DEG = DEFAULT_HYSTERESIS_DEG
    TORSO_SHARE = DEFAULT_TORSO_SHARE
    TORSO_SPEED_DEG = DEFAULT_TORSO_SPEED_DEG
    HEAD_RECENTER_DEG = DEFAULT_HEAD_RECENTER_DEG
    MAX_BODY_DEG = 70.0
    PITCH_MIN, PITCH_MAX = -25.0, 20.0
    LOST_TIMEOUT_S = 3.0
    NEUTRAL_STEP_DEG = 10.0
    MIN_CHANGE_DEG = spf.DEFAULT_DEADBAND_DEG   # env REACHY_MOTOR_DEADBAND_DEG
    MOVE_DURATION_S = 0.6

    def __init__(self) -> None:
        self.hfov = _fov("REACHY_CAMERA_HFOV_DEG", self.HFOV_DEG)
        self.vfov = _fov("REACHY_CAMERA_VFOV_DEG", self.VFOV_DEG)
        self.reset()

    def reset(self) -> None:
        self.body = 0.0
        self.gaze = 0.0
        self.pitch = 0.0
        self.last_seen: Optional[float] = None
        self._resync = False
        self._actual_after_gesture: Optional[Sequence[float]] = None
        self._ema_yaw = spf.Ema()     # world-frame aim point, degrees
        self._ema_pitch = spf.Ema()
        self._rate = spf.RateLimiter()
        self._sent_body: Optional[float] = None
        self._sent_pose: Optional[tuple[float, float, float]] = None
        self._body_engaged = False
        self.lock_since = None
        self.lock_error_deg = float("inf")

    def _min_change(self) -> float:
        """Send-deadband (deg): the env knob when set, else the class default."""
        if spf.DEADBAND_ENV in os.environ:
            return spf.deadband_deg()
        return self.MIN_CHANGE_DEG

    def _fine_band(self) -> float:
        return resolve_knob(SETTING_FINE_BAND, FINE_BAND_ENV,
                            self.HEAD_FINE_DEG, 2.0, 30.0)

    def _hysteresis(self) -> float:
        return _env_float(HYSTERESIS_ENV, self.HYSTERESIS_DEG, 0.5, 10.0)

    def _torso_share(self) -> float:
        return resolve_knob(SETTING_TORSO_SHARE, TORSO_SHARE_ENV,
                            self.TORSO_SHARE, 0.3, 1.0)

    def _torso_speed(self) -> float:
        return resolve_knob(SETTING_TORSO_SPEED, TORSO_SPEED_ENV,
                            self.TORSO_SPEED_DEG, 2.0, 30.0)

    def _recenter_rate(self) -> float:
        return resolve_knob(SETTING_HEAD_RECENTER, HEAD_RECENTER_ENV,
                            self.HEAD_RECENTER_DEG, 1.0, 25.0)

    def _body_limit(self) -> float:
        return body_limit_deg(self.MAX_BODY_DEG)

    def _head_limit(self) -> float:
        return head_limit_deg()

    @property
    def engaged(self) -> bool:
        """Off neutral (a release / return-to-neutral is owed)."""
        return (abs(self.body) > 0.1 or abs(self.gaze) > 0.1
                or abs(self.pitch) > 0.1)

    def target_error_deg(self, target: Target) -> float:
        yaw = abs(-target.nx * self.hfov / 2.0)
        pitch = abs(target.ny * self.vfov / 2.0)
        return (yaw * yaw + pitch * pitch) ** 0.5

    def lock_held_s(self, now: float) -> float:
        if self.lock_since is None:
            return 0.0
        return max(0.0, float(now) - self.lock_since)

    def is_locked(self, now: float, hold_s: Optional[float] = None,
                  err_deg: Optional[float] = None) -> bool:
        try:
            from ..expression.anim_handoff import lock_err_deg, lock_hold_s
            hold = lock_hold_s() if hold_s is None else hold_s
            err = lock_err_deg() if err_deg is None else err_deg
        except Exception:
            hold = 1.5 if hold_s is None else hold_s
            err = 8.0 if err_deg is None else err_deg
        return (self.lock_since is not None
                and self.lock_held_s(now) >= hold
                and self.lock_error_deg <= err)

    def observe(self, target: Optional[Target], now: float):
        """Update lock / last-seen from vision without commanding motors."""
        if target is None:
            self.lock_since = None
            self.lock_error_deg = float("inf")
            return None
        err = self.target_error_deg(target)
        self.lock_error_deg = err
        self.last_seen = now
        try:
            from ..expression.anim_handoff import lock_err_deg
            lim = lock_err_deg()
        except Exception:
            lim = 8.0
        if err <= lim:
            if self.lock_since is None:
                self.lock_since = now
        else:
            self.lock_since = None
        return None

    def pause(self, now: float,
              actual: Optional[Sequence[float]] = None) -> None:
        """A gesture owns the motors: don't count it as a lost target, and
        re-assert our pose before trusting the next frame (the gesture may
        have moved the head).

        Issue #77: ``actual`` is ``(body, gaze, pitch)`` degrees of the live
        pose after the gesture (unknown axes may be ``None``). A resync is
        only sent when that pose has drifted beyond the send-deadband from
        the last commanded track pose — identical resyncs are skipped.
        """
        if self.last_seen is not None:
            self.last_seen = now
        self._resync = True
        self._actual_after_gesture = actual

    def _cmd(self, reason: str, duration: Optional[float] = None,
             *, force_body: bool = True) -> TrackCommand:
        head_lim = self._head_limit()
        head_yaw = _clip(self.gaze, self.body - head_lim, self.body + head_lim)
        safe = spf.clamp_away_from_limits(self.body, head_yaw, self.pitch)
        body = round(safe.body_yaw, 2)
        body_changed = (force_body or self._sent_body is None
                        or abs(body - self._sent_body) >= self._min_change())
        if body_changed:
            self._sent_body = body
        pose = (body, round(safe.head_yaw, 2), round(safe.head_pitch, 2))
        self._sent_pose = pose
        return TrackCommand(pose[0], pose[1], pose[2],
                            duration or self.MOVE_DURATION_S, reason,
                            body_changed=body_changed)

    def _pose_drifted(
        self,
        desired: Sequence[float],
        actual: Optional[Sequence[float]],
    ) -> bool:
        """True iff a comparable axis of ``actual`` (or last sent) is off."""
        ref = actual if actual is not None else self._sent_pose
        if ref is None:
            return True
        known: list[float] = []
        want: list[float] = []
        for d, a in zip(desired, ref):
            if a is None:
                continue
            try:
                known.append(float(a))
                want.append(float(d))
            except (TypeError, ValueError):
                continue
        if not known:
            return False
        return spf.exceeds_deadband(want, known, self._min_change())

    def step(self, target: Optional[Target], now: float) -> Optional[TrackCommand]:
        if self._resync:
            self._resync = False
            if not self.engaged:
                return None
            desired = (self.body, self.gaze, self.pitch)
            if not self._pose_drifted(desired, self._actual_after_gesture):
                return None
            self._rate.mark(now)
            return self._cmd("resync")
        if target is None:
            self.observe(None, now)
            if self.last_seen is None or now - self.last_seen < self.LOST_TIMEOUT_S:
                return None
            if not self.engaged:
                self.last_seen = None
                return None
            self._ema_yaw.reset()          # stale aim point: start fresh
            self._ema_pitch.reset()
            self.body = _step(self.body, 0.0, self.NEUTRAL_STEP_DEG)
            self.gaze = _step(self.gaze, 0.0, self.NEUTRAL_STEP_DEG)
            self.pitch = _step(self.pitch, 0.0, self.NEUTRAL_STEP_DEG)
            if not self.engaged:
                self.body = self.gaze = self.pitch = 0.0
                self._body_engaged = False
            return self._cmd("lost->neutral", duration=1.0)

        self.last_seen = now
        self.observe(target, now)
        old = (self.body, self.gaze, self.pitch)
        yaw_err = -target.nx * self.hfov / 2.0          # right of centre -> turn right (-)
        pitch_err = target.ny * self.vfov / 2.0         # below centre -> look down (+)
        # Low-pass the aim point in the world frame (where we look + where
        # the camera sees them): keypoint jitter is smoothed, our own head
        # motion is not (a fixed person is a constant world target).
        yaw_err = self._ema_yaw.update(self.gaze + yaw_err) - self.gaze
        pitch_err = self._ema_pitch.update(self.pitch + pitch_err) - self.pitch
        # Rate cap: don't re-target a goto still interpolating the last one.
        # State is left untouched so the next allowed tick acts on fresh data.
        if not self._rate.ready(now):
            return None
        if abs(pitch_err) >= self.PITCH_DEADBAND_DEG:
            goal = self.pitch + self.GAIN * pitch_err
            self.pitch = _clip(_step(self.pitch, goal, self.MAX_PITCH_STEP_DEG),
                               self.PITCH_MIN, self.PITCH_MAX)
        split = split_yaw_error(
            yaw_err, self.body, self.gaze, self._body_engaged,
            fine_band=self._fine_band(),
            hysteresis=self._hysteresis(),
            torso_share=self._torso_share(),
            torso_speed=self._torso_speed(),
            head_step=self.MAX_YAW_STEP_DEG,
            recenter_rate=self._recenter_rate(),
            body_limit=self._body_limit(),
            head_limit=self._head_limit(),
            gain=self.GAIN,
            deadband=self.YAW_DEADBAND_DEG,
        )
        self.body = split.body
        self.gaze = split.gaze
        self._body_engaged = split.engaged
        new = (self.body, self.gaze, self.pitch)
        if not spf.exceeds_deadband(new, old, self._min_change()):
            self.body, self.gaze, self.pitch = old   # sub-deadband: send nothing
            return None
        self._rate.mark(now)
        return self._cmd(f"track {target.kind} nx={target.nx:+.2f} ny={target.ny:+.2f}",
                         force_body=False)

    ORIENT_DURATION_S = 0.9

    def orient(self, target: Optional[Target], now: float) -> Optional[TrackCommand]:
        """Engagement (a wave): turn the whole torso to face the person in one
        move, head centred on the body; fine head tracking takes over after.
        Re-asserted (resync) after the greeting gesture, which may swing the
        body back."""
        self.reset()
        if target is None:
            return None
        yaw_err = -target.nx * self.hfov / 2.0
        pitch_err = target.ny * self.vfov / 2.0
        self.gaze = self.body = _clip(yaw_err, -self.MAX_BODY_DEG, self.MAX_BODY_DEG)
        self.pitch = _clip(self.GAIN * pitch_err, self.PITCH_MIN, self.PITCH_MAX)
        self.last_seen = now
        if not self.engaged:
            return None
        self._resync = True
        return self._cmd(f"orient body to {target.kind} nx={target.nx:+.2f}",
                         duration=self.ORIENT_DURATION_S)

    def release(self) -> Optional[TrackCommand]:
        """Chat over: one smooth move back to neutral (if off neutral)."""
        was = self.engaged
        self.reset()
        return self._cmd("release", duration=1.2) if was else None
