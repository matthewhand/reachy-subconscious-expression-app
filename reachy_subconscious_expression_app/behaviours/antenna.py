"""Antenna-listening idle animation — a grouped ambient-noise meter.

When the robot is awake and idle (no desire playing) and on wall power
(the ``FeatureProfile.antenna_listening`` flag), both antennas rise to a height
that reflects the ambient-noise CLASS — as if the robot is leaning in to
listen. The height is **quantised to the five noise classes** (silent..very_loud)
and **debounced**, so the antennas hold a steady, deliberate posture and only
step when the room's noise class actually changes — never the nervous,
continuous "wiggle" that tracking raw RMS produced. The baseline (silent / no
data) is 50 % raised — the resting "I'm listening" stance — up to 100 % at
``very_loud``. A wake-word (or similar activity event) resets it to baseline.

This is a *pure controller*. It computes a target antenna pose (two angles in
radians) from the ambient-noise file and hands it back to the caller. It does
**not** import the SDK and does **not** hold the motor lock — the single
motor-owner thread (the subconscious service loop, M1.7) is the only place
allowed to actually command motors, so it is the one that calls
``reachy.set_target(antennas=listener.pose_for_current_noise())``.

Gating for the idle animation (all must hold, decided by the caller):
  * the listening toggle is on (default-off, persistent — :func:`enabled`),
  * the active power profile allows it (``profile.antenna_listening``),
  * motors are awake, and
  * nothing is playing (we are in the idle branch of the motor loop).

Emotion / wake / guard / move writes use a separate default-on flag
(:func:`allow_writes`). The listening file only gates this idle animation.

The listening toggle is persistent so an operator's "turn the listening
animation off" choice survives a reboot.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path
from typing import List, Optional, Sequence

from ..core.ephemeral_paths import path_for
from ..core.state_paths import persistent_path

log = logging.getLogger("antenna")

# Two antennas: index 0 = left, 1 = right. ``set_target(antennas=...)`` wants a
# 1-D pair of angles in radians.
LEFT = 0
RIGHT = 1
REST_ANGLE = 0.0  # both antennas down/neutral
ANTENNA_MOTOR_IDS = ("left_antenna", "right_antenna")

# Kill switch for ALL antenna motor commands + XL330 torque drop.
# Was True while the root cause of the servo "weird vibrating" was unknown:
# rest-hold ``set_target(antennas=0)`` keeps torque on and hunts the XL330s.
# That root cause is FIXED — the rest path now torque-offs the antennas
# (``release_antennas``) instead of holding a pose, and pose updates are
# deadbanded (``POSE_DEADBAND_RAD``) with an adaptive poll (5 s moving /
# 20 s holding) so a held pose is never continuously poked. The persistent
# /antenna listening toggle only gates the noise-follow idle animation
# (default OFF; opt in from the dashboard or ``set_enabled(True)``).
# Emotion / wake / guard / move writes use :func:`allow_writes` (default ON).
HARD_DISABLE = False


# ---- idle-animation toggle (persistent, default-off) --------------------

# Persistent: an operator's choice to silence the listening animation should
# survive a reboot. File contents: "on" | "off" (missing == off / default).
ANTENNA_LISTENING_FILE: Path = persistent_path(
    "REACHY_ANTENNA_LISTENING_FILE", "antenna-listening"
)
ANTENNA_WRITES_FILE: Path = persistent_path(
    "REACHY_ANTENNA_WRITES_FILE", "antenna-writes"
)


def enabled() -> bool:
    """Whether the antenna-listening animation is enabled. Default-OFF: a
    missing/malformed file means OFF — the operator opts in (from the
    dashboard) to the antennas tracking the room's noise level.

    ``HARD_DISABLE`` wins: even an ``on`` file stays off until that flag
    is flipped in code.
    """
    if HARD_DISABLE:
        return False
    try:
        raw = ANTENNA_LISTENING_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return False
    except Exception:
        log.debug("antenna enabled() read failed", exc_info=True)
        return False
    return raw in ("on", "1", "true", "yes")  # anything else (incl. "") -> off


def set_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    ANTENNA_LISTENING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ANTENNA_LISTENING_FILE.with_suffix(
        ANTENNA_LISTENING_FILE.suffix + f".tmp.{os.getpid()}"
    )
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, ANTENNA_LISTENING_FILE)
    log.info("antenna listening set to %s", v)


# ---- write gate (emotions, wake, guard, moves) --------------------------
#
# Separate from the listening-animation file. Missing == on so an emotion
# can move the antennas while the idle animation stays off. ``HARD_DISABLE``
# still kills every write.

def allow_writes() -> bool:
    """Whether emotion / wake / guard / move paths may command antennas.

    Default-ON: a missing writes file means on. The listening file is
    ignored here. ``HARD_DISABLE`` wins.
    """
    if HARD_DISABLE:
        return False
    try:
        raw = ANTENNA_WRITES_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("antenna allow_writes() read failed", exc_info=True)
        return True
    if raw in ("off", "0", "false", "no"):
        return False
    return True


def set_allow_writes(value: bool) -> None:
    """Persist the writes flag. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    ANTENNA_WRITES_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ANTENNA_WRITES_FILE.with_suffix(
        ANTENNA_WRITES_FILE.suffix + f".tmp.{os.getpid()}"
    )
    with open(tmp, "w", encoding="utf-8") as _f:
        _f.write(v)
        _f.flush()
        os.fsync(_f.fileno())
    os.replace(tmp, ANTENNA_WRITES_FILE)
    log.info("antenna writes set to %s", v)


def should_release_at_rest(*, playing: bool,
                           conversation_active: bool = False) -> bool:
    """Drop antenna torque only when idle animation is off and nothing plays.

    A live chat holds a fixed neutral pose with torque on (see
    :class:`ChatAntennaHold`). Releasing mid-chat after every micro_head
    let the XL330s go limp, sag ~14°, and get knocked by tracking.
    """
    if conversation_active:
        return False
    return (not playing) and (not enabled())


HOLD = "hold"
RELEASE = "release"
CUT = "cut"  # torque off after a hold settles; the chat keeps going
NONE = "none"
# Time for the XL330s to reach the hold pose before torque is cut. Left
# powered at [0, 0] the right antenna hunts 0.003-0.014 rad (live wobble).
HOLD_SETTLE_S = 0.5


def hold_neutral(reachy) -> bool:
    """One torque-on write of the fixed rest pose. Not a hold loop.

    The XL330s keep that pose themselves. Callers must not re-issue this
    every tick — a second write is allowed only after a clip that moved
    the antennas (one restore). Never raises.
    """
    if reachy is None or not allow_writes():
        return False
    setter = getattr(reachy, "_antenna_ungated_set_target", None)
    if not callable(setter):
        setter = getattr(reachy, "set_target", None)
    if not callable(setter):
        return False
    try:
        setter(antennas=[REST_ANGLE, REST_ANGLE])
        log.info("antenna chat-hold neutral")
        _obs_torque(True)
        return True
    except Exception:
        log.debug("antenna chat-hold failed", exc_info=True)
        return False


class ChatAntennaHold:
    """Once-off torque-on write of a fixed pose; the servo holds it.

    Live evidence (2026-10): the think-cue ponder never started. Jitter
    was ``release_antennas`` ~0.15 s after each anim-handoff restore for
    a head-only micro_head (~25–26 s). ``_antenna_rested`` was cleared
    after every desire (service loop), then the idle tick torque-off'd
    the XL330s.

    This is **not** ongoing adjustments. One ``set_target(antennas=[0,0])``
    at chat start. No periodic re-writes. If an emotion clip commands
    antennas, exactly one restore to the hold pose after the clip ends.
    Release only when the chat ends or motors rest / sleep.

    Each hold write (chat start, post-clip restore) is followed, after
    ``HOLD_SETTLE_S``, by one torque-off (``CUT``): the servo reaches the
    pose and then stays unpowered instead of hunting for the whole chat.
    """

    def __init__(self, *, clock=time.monotonic) -> None:
        self.held = False
        self.released = False
        self.powered = False
        self._clock = clock
        self._cut_due: float | None = None

    def note_motion_done(
        self,
        *,
        conversation_active: bool,
        antennas_moved: bool = False,
    ) -> None:
        """After a desire. Head-only moves do not re-arm a write.

        If a clip commanded antennas, drop ``held`` so the next tick
        issues exactly one restore to the fixed hold pose.
        """
        if not conversation_active:
            # A post-chat desire (or idle gesture) may re-torque antennas.
            # Allow one later at-rest release, matching the old
            # ``_antenna_rested = False`` after a desire outside chat.
            # Idle ticks do not reset this — that was the live jitter.
            self.released = False
            return
        if antennas_moved and self.held:
            self.held = False

    def decide(
        self,
        *,
        conversation_active: bool,
        motors_at_rest: bool,
        playing: bool = False,
    ) -> str:
        if conversation_active and not motors_at_rest:
            if not self.held:
                return HOLD
            if (self._cut_due is not None and not playing
                    and self._clock() >= self._cut_due):
                return CUT
            return NONE
        if self.held:
            return RELEASE
        if not self.released and should_release_at_rest(
                playing=playing, conversation_active=False):
            return RELEASE
        return NONE

    def apply(self, reachy, action: str) -> bool:
        if action == HOLD:
            ok = hold_neutral(reachy)
            # Mark held even on failure so the 10 Hz idle tick does not
            # rapid-fire set_target. One attempt per hold cycle.
            self.held = True
            self.released = False
            self.powered = ok
            self._cut_due = (self._clock() + HOLD_SETTLE_S) if ok else None
            return ok
        if action == CUT:
            ok = release_antennas(reachy)
            self._cut_due = None
            self.powered = not ok
            if ok:
                log.info("antenna chat-hold settled; torque off")
            return ok
        if action == RELEASE:
            ok = release_antennas(reachy)
            self.held = False
            self.released = True
            self._cut_due = None
            self.powered = False
            return ok
        return False


def tick_chat_antenna(
    hold: ChatAntennaHold,
    reachy,
    *,
    conversation_active: bool,
    motors_at_rest: bool,
    motor_paused: bool = False,
    playing: bool = False,
) -> str:
    """Motor-owner hook: at most one hold or one release per call.

    HOLD is issued only when ``hold.held`` is False (chat start, or one
    restore after a clip that moved antennas). Repeating this every tick
    while already held is a no-op — no periodic ``set_target``.
    """
    if motor_paused:
        return NONE
    action = hold.decide(
        conversation_active=conversation_active,
        motors_at_rest=motors_at_rest,
        playing=playing,
    )
    if action == HOLD and motors_at_rest:
        return NONE
    if action == CUT and motors_at_rest:
        return NONE
    if action in (HOLD, RELEASE, CUT):
        hold.apply(reachy, action)
        return action
    return NONE


def _obs_torque(on: bool) -> None:
    """Issue #205: last antenna torque write, for the Health pane."""
    try:
        from ..core import obs_status
        obs_status.set_flag("antenna_torque", "on" if on else "off")
    except Exception:
        pass


def release_antennas(reachy) -> bool:
    """Torque-off the XL330 antennas. Best-effort; never raises.

    Rest-hold ``set_target(antennas=0)`` keeps torque on and is what made
    the servos hunt/vibrate while the listening toggle was already off.
    """
    if reachy is None:
        return False
    disable = getattr(reachy, "disable_motors", None)
    if not callable(disable):
        return False
    try:
        disable(ids=list(ANTENNA_MOTOR_IDS))
        log.info("antenna torque off")
        _obs_torque(False)
        return True
    except Exception:
        log.debug("antenna torque off failed", exc_info=True)
        return False


def filter_target_kwargs(kwargs: dict) -> dict:
    """Drop ``antennas=`` when the persistent gate is off."""
    if allow_writes() or "antennas" not in kwargs:
        return kwargs
    out = dict(kwargs)
    out.pop("antennas", None)
    return out


# Positional index of ``body_yaw`` in SDK ``goto_target(head, antennas,
# duration, method, body_yaw)``.
_GOTO_BODY_YAW_POS = 4


def keep_body_yaw_kwargs(args: tuple, kwargs: dict) -> dict:
    """Issue #54 — default ``body_yaw`` to None (keep the torso) on gotos.

    SDK ``goto_target`` defaults ``body_yaw=0.0``, so every head-only or
    antenna-only goto (nudges, head level, pitch corrections, the SDK's own
    wake_up/goto_sleep home moves) silently re-centred the torso — the
    "body yank". Callers that mean centre pass ``body_yaw=0.0`` explicitly.
    """
    if "body_yaw" in kwargs or len(args) > _GOTO_BODY_YAW_POS:
        return kwargs
    out = dict(kwargs)
    out["body_yaw"] = None
    return out


def gate_reachy(reachy, *, hold_rest: bool = False):
    """Wrap motor writes so antenna joints are skipped.

    Installed once per handle. Recorded primitives call ``set_target`` per
    frame with ``antennas=``; wake/home use ``goto_target(antennas=...)``.
    ``enable_motors`` / ``wake_up`` re-torque every XL330. Torque is
    dropped again only when writes are off — not after every wake when
    the idle animation is merely off (issue #155). ``hold_rest`` is
    ignored — a rest ``set_target`` is what made the antennas vibrate.
    """
    del hold_rest  # never rest-hold; that hunts the XL330s
    if reachy is None:
        return reachy
    if not getattr(reachy, "_antenna_write_gate", False):
        orig_set = getattr(reachy, "set_target", None)
        orig_goto = getattr(reachy, "goto_target", None)
        orig_ant = getattr(reachy, "set_target_antenna_joint_positions", None)
        orig_joints = getattr(reachy, "set_joint_positions", None)
        orig_goto_j = getattr(reachy, "goto_joint_positions", None)
        orig_enable = getattr(reachy, "enable_motors", None)
        orig_wake = getattr(reachy, "wake_up", None)

        if callable(orig_set):
            def set_target(*args, **kwargs):
                return orig_set(*args, **filter_target_kwargs(kwargs))
            reachy.set_target = set_target
            reachy._antenna_ungated_set_target = orig_set
        if callable(orig_goto):
            def goto_target(*args, **kwargs):
                return orig_goto(*args, **keep_body_yaw_kwargs(
                    args, filter_target_kwargs(kwargs)))
            reachy.goto_target = goto_target
            reachy._antenna_ungated_goto_target = orig_goto
        # play_move evaluates frames then calls this — not set_target(antennas=).
        if callable(orig_ant):
            def set_target_antenna_joint_positions(antennas):
                if not allow_writes():
                    return None
                return orig_ant(antennas)
            reachy.set_target_antenna_joint_positions = set_target_antenna_joint_positions
        if callable(orig_joints):
            def set_joint_positions(*args, **kwargs):
                if not allow_writes():
                    kwargs = dict(kwargs)
                    kwargs.pop("antennas_joint_positions", None)
                return orig_joints(*args, **kwargs)
            reachy.set_joint_positions = set_joint_positions
        if callable(orig_goto_j):
            def goto_joint_positions(*args, **kwargs):
                if not allow_writes():
                    kwargs = dict(kwargs)
                    kwargs.pop("antennas_joint_positions", None)
                return orig_goto_j(*args, **kwargs)
            reachy.goto_joint_positions = goto_joint_positions
        if callable(orig_enable):
            def enable_motors(*args, **kwargs):
                try:
                    return orig_enable(*args, **kwargs)
                finally:
                    if not allow_writes():
                        release_antennas(reachy)
            reachy.enable_motors = enable_motors
        if callable(orig_wake):
            def wake_up(*args, **kwargs):
                # SDK wake_up re-torques every XL330 then often times out.
                # Drop antenna torque even when the pose confirm fails.
                try:
                    return orig_wake(*args, **kwargs)
                finally:
                    if not allow_writes():
                        release_antennas(reachy)
            reachy.wake_up = wake_up
        reachy._antenna_write_gate = True
        log.info("antenna write gate installed (enabled=%s hard_disable=%s)",
                 enabled(), HARD_DISABLE)
    if not allow_writes():
        release_antennas(reachy)
    return reachy


# ---- noise -> angle mapping ---------------------------------------------

# Ambient-noise file (M50.1). Stays on /tmp by design (re-published often).
AMBIENT_NOISE_FILE: Path = path_for("ambient_noise")

# RMS window mapped onto the antenna's travel. rms is 0.0-1.0 but a room
# rarely exceeds ~0.3, so by default we map [0, 0.3] -> [rest, max].
NOISE_FLOOR = float(os.environ.get("REACHY_ANTENNA_NOISE_FLOOR", "0.0"))
NOISE_CEIL = float(os.environ.get("REACHY_ANTENNA_NOISE_CEIL", "0.30"))
# Max raised angle in radians. Conservative so we stay well inside joint limits.
MAX_ANGLE = float(os.environ.get("REACHY_ANTENNA_MAX_ANGLE", "1.0"))
# Treat the ambient file as stale (and hold at rest) after this many seconds.
STALE_AFTER_S = float(os.environ.get("REACHY_ANTENNA_STALE_S", "30"))

# Skip re-commanding when the live joints (or last commanded pose) are within
# this many radians of the new target. XL330 antennas hunt around a mechanical
# stiff / high-torque region if we keep poking a held pose; ~0.08 rad (~4.6°)
# swallows compliance-drift without swallowing a full noise-band step
# (0.125 rad at MAX_ANGLE=1.0).
POSE_DEADBAND_RAD = float(os.environ.get("REACHY_ANTENNA_DEADBAND_RAD", "0.08"))

# Motor-loop poll while a NEW pose is in flight. The subconscious loop itself
# ticks every 0.1 s (e-stop / queue drain) — that cadence must NOT drive
# antenna set_target calls.
DEFAULT_UPDATE_S = 5.0
# Back-off once we are inside the deadband of the target (settled or hunting
# around a stiff point). Env floors at UPDATE so hold is never faster.
DEFAULT_HOLD_S = 20.0



def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, str(default)))
    except (TypeError, ValueError):
        return default


def update_interval_s() -> float:
    """Seconds between antenna polls while a pose change is in flight."""
    return max(0.5, _env_float("REACHY_ANTENNA_UPDATE_S", DEFAULT_UPDATE_S))


def hold_interval_s() -> float:
    """Seconds between antenna polls once inside the target deadband."""
    return max(update_interval_s(), _env_float("REACHY_ANTENNA_HOLD_S", DEFAULT_HOLD_S))


def poll_interval_s(*, near_target: bool) -> float:
    """Adaptive tick: slow while moving, much slower when holding / hunting."""
    return hold_interval_s() if near_target else update_interval_s()


def pose_max_delta(a: Sequence[float], b: Sequence[float]) -> float:
    """Largest absolute per-joint delta between two antenna poses."""
    n = min(len(a), len(b))
    if n == 0 or len(a) != len(b):
        return float("inf")
    return max(abs(float(a[i]) - float(b[i])) for i in range(n))


def within_deadband(
    target: Optional[Sequence[float]],
    reference: Optional[Sequence[float]],
    *,
    deadband: Optional[float] = None,
) -> bool:
    """True when every joint of ``target`` is within ``deadband`` of ``reference``."""
    if target is None or reference is None:
        return False
    if len(target) != len(reference) or not target:
        return False
    db = POSE_DEADBAND_RAD if deadband is None else float(deadband)
    return pose_max_delta(target, reference) <= db


def should_command_pose(
    target: Optional[Sequence[float]],
    *,
    current: Optional[Sequence[float]] = None,
    last_sent: Optional[Sequence[float]] = None,
    deadband: Optional[float] = None,
) -> bool:
    """Whether to issue ``set_target(antennas=target)``.

    Skip when the live joints (preferred — hunting around a stiff point) or
    the last commanded pose already sit within the deadband of ``target``.
    Re-sending a held pose is what makes the XL330s visibly wobble.
    """
    if target is None:
        return False
    if current is not None and within_deadband(target, current, deadband=deadband):
        return False
    if last_sent is not None and within_deadband(target, last_sent, deadband=deadband):
        return False
    return True


def _read_avg_rms(now: Optional[float] = None) -> Optional[float]:
    """Read the *average* ambient RMS (M50.1 ``rms_5min_avg``, falling back to
    ``rms_now``). Returns None if missing/stale/malformed — caller holds rest.
    """
    now = time.time() if now is None else now
    p = AMBIENT_NOISE_FILE
    if not p.exists():
        return None
    try:
        if (now - p.stat().st_mtime) > STALE_AFTER_S:
            return None
        data = json.loads(p.read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    val = data.get("rms_5min_avg")
    if val is None:
        val = data.get("rms_now")
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def noise_to_angle(rms: Optional[float]) -> float:
    """Map an average RMS (0.0-1.0) to an antenna angle in radians, clamped to
    ``[REST_ANGLE, MAX_ANGLE]``. None / sub-floor noise -> rest."""
    if rms is None:
        return REST_ANGLE
    span = NOISE_CEIL - NOISE_FLOOR
    if span <= 0:
        return REST_ANGLE
    frac = (rms - NOISE_FLOOR) / span
    if frac <= 0:
        return REST_ANGLE
    if frac >= 1:
        return MAX_ANGLE
    return REST_ANGLE + frac * (MAX_ANGLE - REST_ANGLE)


# ---- noise CLASSIFICATION -> antenna band (grouped, hysteretic) ----------
#
# The antenna no longer tracks raw RMS continuously — that produced a constant
# micro-"wiggle" as the average drifted. Instead it snaps to one of the FIVE
# ambient-noise CLASSES, each a fixed antenna height, so it only MOVES when the
# room's noise class actually changes and holds rock-steady within a class. A
# debounce (hysteresis) makes a new class persist a couple of reads before the
# antenna follows, killing flutter at a band boundary.
#
# Heights run 50 % (silent — the resting "I'm listening" posture) to 100 %
# (very_loud): a quiet room sits the antennas half-raised and they perk up as it
# gets louder. BOTH antennas move together, so the pair reads as one noise meter.
BAND_ORDER: tuple[str, ...] = ("silent", "quiet", "normal", "loud", "very_loud")

DEFAULT_BAND_FRACTIONS = {
    "silent": 0.50,
    "quiet": 0.625,
    "normal": 0.75,
    "loud": 0.875,
    "very_loud": 1.00,
}


def band_fractions() -> dict[str, float]:
    """Per-class antenna height as a fraction of ``MAX_ANGLE`` (each in [0,1]).

    Env override ``REACHY_ANTENNA_BAND_FRACTIONS`` = 5 CSV floats for
    silent,quiet,normal,loud,very_loud. Malformed -> defaults.
    """
    raw = os.environ.get("REACHY_ANTENNA_BAND_FRACTIONS")
    if not raw:
        return dict(DEFAULT_BAND_FRACTIONS)
    parts = [p.strip() for p in raw.split(",")]
    if len(parts) != 5:
        log.warning("REACHY_ANTENNA_BAND_FRACTIONS=%r — need 5 CSV floats; using defaults", raw)
        return dict(DEFAULT_BAND_FRACTIONS)
    try:
        vals = [max(0.0, min(1.0, float(p))) for p in parts]
    except ValueError:
        log.warning("REACHY_ANTENNA_BAND_FRACTIONS=%r — non-float entry; using defaults", raw)
        return dict(DEFAULT_BAND_FRACTIONS)
    return dict(zip(BAND_ORDER, vals))


def band_debounce() -> int:
    """Consecutive reads a NEW class must persist before the antenna follows.

    >=3 (raised) means stray readings / borderline false-positive classifications
    are less likely to twitch the antennas (servo noise). Env override still works.
    """
    try:
        return max(1, int(os.environ.get("REACHY_ANTENNA_BAND_DEBOUNCE", "3")))
    except (TypeError, ValueError):
        return 3


def band_angle(band: str) -> float:
    """Antenna angle (radians) for a noise class — its fraction of MAX_ANGLE."""
    frac = band_fractions().get(band, DEFAULT_BAND_FRACTIONS["silent"])
    return REST_ANGLE + frac * (MAX_ANGLE - REST_ANGLE)


def _read_classification(now: Optional[float] = None) -> Optional[str]:
    """Read the published ambient-noise CLASS (silent..very_loud) from the
    ambient file. None if missing/stale/unknown — caller holds the baseline."""
    now = time.time() if now is None else now
    p = AMBIENT_NOISE_FILE
    try:
        if not p.exists() or (now - p.stat().st_mtime) > STALE_AFTER_S:
            return None
        data = json.loads(p.read_text())
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    c = data.get("classification")
    return c if c in BAND_ORDER else None


# ---- the listener controller --------------------------------------------


class AntennaListener:
    """Maps the ambient-noise CLASS to a steady antenna height, with debounce
    hysteresis so it groups into discrete steps instead of wiggling. Both
    antennas move together — the pair reads as one noise-level meter.

    The baseline (no data / ``silent``) is 50 % raised — the resting
    "I'm listening" posture — rising to 100 % at ``very_loud``.
    """

    def __init__(self, rng: Optional[random.Random] = None) -> None:
        # rng kept for signature back-compat (the old random-ear pick); unused
        # now that both antennas track the level together.
        self._rng = rng or random.Random()
        self._band = "silent"           # current committed class
        self._pending: Optional[str] = None
        self._pending_n = 0
        self._sent_band: Optional[str] = None  # last band we actually sent a motor command for
        self._sent_pose: Optional[List[float]] = None

    @property
    def band(self) -> str:
        """The class the antenna is currently committed to (post-debounce)."""
        return self._band

    @property
    def last_sent_pose(self) -> Optional[List[float]]:
        """Last pose returned for a motor command, or None after reset."""
        return None if self._sent_pose is None else list(self._sent_pose)

    def mark_sent(self, pose: List[float]) -> None:
        """Record a pose the motor owner actually issued (deadband reference)."""
        self._sent_pose = list(pose)

    def reset(self) -> None:
        """Drop back to the listening baseline. Called on a wake / activity
        event so the gesture re-anchors at 50 %."""
        self._band = "silent"
        self._pending = None
        self._pending_n = 0
        self._sent_band = None  # force a motor command on next poll
        self._sent_pose = None

    def _commit(self, raw: str) -> str:
        """Apply debounce hysteresis to a freshly-read class; return the
        committed class (only changes once a new class persists)."""
        if raw == self._band:
            self._pending, self._pending_n = None, 0
            return self._band
        if raw == self._pending:
            self._pending_n += 1
        else:
            self._pending, self._pending_n = raw, 1
        if self._pending_n >= band_debounce():
            self._band = raw
            self._pending, self._pending_n = None, 0
        return self._band

    def pose_for_band(self, band: str) -> List[float]:
        """Two-element antenna target [left, right] for a class.

        The antennas are MIRROR-MOUNTED, so a symmetric raise needs the left
        negated against the right — the same ``[-a, a]`` convention the neutral
        pose uses (``motion_executor`` stand-straight). Feeding both the same
        signed angle (the old ``[angle, angle]``) made the pair lean the same
        physical way, which read as a lop-sided "both on one side" posture.
        No debounce (caller-supplied class is used)."""
        angle = band_angle(band if band in BAND_ORDER else "silent")
        return [-angle, angle]

    def pose_for_classification(self, classification: Optional[str]) -> List[float]:
        """Debounce the given class then return the antenna target. None /
        unknown class -> baseline (silent / 50 %)."""
        raw = classification if classification in BAND_ORDER else "silent"
        return self.pose_for_band(self._commit(raw))

    def pose_for_current_noise(self, now: Optional[float] = None) -> Optional[List[float]]:
        """Read the live ambient class and return the antenna target only when
        the committed band has changed since the last call — None means the
        band is unchanged so the caller should skip the motor command.

        This prevents compliance-drift micro-jiggle: re-sending the same
        target angle every second causes motors to visibly correct tiny drifts
        even though nothing changed."""
        raw = _read_classification(now)
        raw = raw if raw in BAND_ORDER else "silent"
        committed = self._commit(raw)
        pose = self.pose_for_band(committed)
        # Same band, or the new band's angles sit inside the last command's
        # deadband: skip — re-sending is what hunts around a stiff point.
        if committed == self._sent_band or within_deadband(pose, self._sent_pose):
            self._sent_band = committed
            return None
        self._sent_band = committed
        self._sent_pose = list(pose)
        return pose
