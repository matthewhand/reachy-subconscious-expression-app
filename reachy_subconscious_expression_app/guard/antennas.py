"""Guard-patrol dual-antenna expression (patrol-thread only).

While guard mode owns the motors, the normal ambient antenna-listening idle
stands down. This controller replaces it with a two-channel gesture:

  * **Rest** — both antennas sit at **half mast** during patrol (not fully
    down). That is the natural listening posture while sweeping.
  * **Left antenna** — ambient microphone level. Rises above half mast with
    loudness, then **decays gradually** back toward half mast. ≤1 Hz updates.
  * **Right antenna** — computer-vision person detection. Each detect cycle
    that sees a person steps UP from half mast; ~2–3 hits reach full raise.
    No-person steps down toward half mast.

Pure controller: reads the ambient-noise file, computes a two-angle pose
``[-left, right]`` (mirror-mount convention), never imports the SDK. The
patrol thread is the sole motor owner in guard mode and applies the pose
via ``reachy.set_target(antennas=...)``.
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Callable, List, Optional, Sequence

from ..core.ephemeral_paths import path_for

from ..behaviours import antenna as antenna_mod

log = logging.getLogger("guard.antennas")

def _gated_set_antennas(set_t, pose):
    """Apply antenna pose only when the persistent /antenna gate is on."""
    if not antenna_mod.allow_writes():
        return False
    set_t(antennas=pose)
    return True


# Antenna indices matching behaviours.antenna / set_target(antennas=...).
LEFT = 0   # mic level
RIGHT = 1  # person vision

# Travel (radians). Keep inside joint comfort; same ballpark as M69 listening.
MAX_ANGLE = float(os.environ.get("REACHY_GUARD_ANTENNA_MAX", "1.0"))
# Half mast — natural rest while on patrol (between full-down and full-up).
REST_ANGLE = float(os.environ.get(
    "REACHY_GUARD_ANTENNA_REST", str(MAX_ANGLE * 0.5)))
REST_ANGLE = max(0.0, min(MAX_ANGLE, REST_ANGLE))
# Travel from rest → full for CV steps.
_CV_TRAVEL = max(1e-6, MAX_ANGLE - REST_ANGLE)
# 3 steps → full raise above rest (2–3 hits as specified).
CV_STEPS_TO_FULL = max(2, int(os.environ.get("REACHY_GUARD_ANTENNA_CV_STEPS", "3")))
CV_STEP = _CV_TRAVEL / float(CV_STEPS_TO_FULL)

# Mic: map RMS [floor, ceil] → [REST, MAX]. Room rarely exceeds ~0.3.
MIC_NOISE_FLOOR = float(os.environ.get("REACHY_GUARD_ANTENNA_MIC_FLOOR", "0.0"))
MIC_NOISE_CEIL = float(os.environ.get("REACHY_GUARD_ANTENNA_MIC_CEIL", "0.30"))
# Rise: jump toward a louder target only if the gap exceeds this fraction
# of the rest→max travel (avoids micro-fidget on the way up).
MIC_RISE_DEADBAND_FRAC = float(os.environ.get("REACHY_GUARD_ANTENNA_MIC_DELTA", "0.08"))
# Decay: radians dropped per second toward quieter target / half-mast rest.
MIC_DECAY_PER_S = float(os.environ.get(
    "REACHY_GUARD_ANTENNA_MIC_DECAY_PER_S", str(_CV_TRAVEL / 4.0)))
# Hard rate limit for mic-driven (and motor) updates.
UPDATE_S = float(os.environ.get("REACHY_GUARD_ANTENNA_UPDATE_S", "1.0"))
# Stale ambient file → treat as no mic sample (hold half mast).
STALE_AFTER_S = float(os.environ.get("REACHY_GUARD_ANTENNA_STALE_S", "30"))

AMBIENT_NOISE_FILE: Path = path_for("ambient_noise")

# Labels that count as "person" for the CV antenna.
PERSON_LABELS = frozenset({"person", "face", "body", "people"})


def _read_rms_now(now: Optional[float] = None) -> Optional[float]:
    """Best-effort live mic RMS (0..1). Prefer ``rms_now`` (fast), fall back to avg."""
    now = time.time() if now is None else now
    p = AMBIENT_NOISE_FILE
    try:
        if not p.exists() or (now - p.stat().st_mtime) > STALE_AFTER_S:
            return None
        data = json.loads(p.read_text())
    except Exception:
        return None
    if not isinstance(data, dict) or data.get("suppressed"):
        return None
    val = data.get("rms_now")
    if val is None:
        val = data.get("rms_5min_avg")
    try:
        return float(val) if val is not None else None
    except (TypeError, ValueError):
        return None


def rms_to_angle(rms: Optional[float]) -> float:
    """Map RMS → raised angle in [REST_ANGLE, MAX_ANGLE]. None → half mast."""
    if rms is None:
        return REST_ANGLE
    span = MIC_NOISE_CEIL - MIC_NOISE_FLOOR
    if span <= 0:
        return REST_ANGLE
    frac = (float(rms) - MIC_NOISE_FLOOR) / span
    if frac <= 0:
        return REST_ANGLE
    if frac >= 1:
        return MAX_ANGLE
    return REST_ANGLE + frac * (MAX_ANGLE - REST_ANGLE)


def labels_include_person(labels: Sequence[str]) -> bool:
    for raw in labels:
        if str(raw or "").strip().lower() in PERSON_LABELS:
            return True
    return False


def detections_include_person(detections: Sequence[object]) -> bool:
    """True if any detection object has a person-like ``label``."""
    labels = []
    for d in detections or ():
        lab = getattr(d, "label", None)
        if lab is None and isinstance(d, dict):
            lab = d.get("label")
        labels.append(str(lab or ""))
    return labels_include_person(labels)


class GuardAntennaController:
    """Stateful dual-antenna pose for the guard patrol thread."""

    def __init__(self) -> None:
        # Start at half mast (natural patrol rest).
        self._mic_angle = REST_ANGLE
        self._cv_angle = REST_ANGLE
        self._last_mic_tick = 0.0   # monotonic
        self._last_sent: Optional[List[float]] = None

    @property
    def mic_angle(self) -> float:
        return self._mic_angle

    @property
    def cv_angle(self) -> float:
        return self._cv_angle

    def reset(self, *, stow: bool = False) -> None:
        """Reset both antennas.

        * Default: back to **half mast** (patrol rest).
        * ``stow=True``: fully down (guard exit).
        """
        floor = 0.0 if stow else REST_ANGLE
        self._mic_angle = floor
        self._cv_angle = floor
        self._last_mic_tick = 0.0
        self._last_sent = None

    def pose(self) -> List[float]:
        """``[-left, right]`` — left tracks mic, right tracks person vision."""
        return [-float(self._mic_angle), float(self._cv_angle)]

    def tick_mic(self, now_mono: Optional[float] = None,
                 rms: Optional[float] = None) -> bool:
        """Update left antenna from mic level. At most once per ``UPDATE_S``.

        * **Rise** (target louder than current): jump up to the target when the
          gap exceeds a small deadband — react quickly to sound.
        * **Decay** (target quieter / silence): ease down by
          ``MIC_DECAY_PER_S * dt`` toward the target (half mast when quiet).

        Returns True if the pose changed.
        """
        now_mono = time.monotonic() if now_mono is None else now_mono
        dt = now_mono - self._last_mic_tick if self._last_mic_tick > 0 else UPDATE_S
        if dt < UPDATE_S:
            return False
        # Cap dt so a long pause doesn't dump the whole antenna in one step.
        dt = min(dt, UPDATE_S * 3.0)
        self._last_mic_tick = now_mono
        if rms is None:
            rms = _read_rms_now()
        target = rms_to_angle(rms)
        before = self._mic_angle

        if target >= self._mic_angle:
            # Rise: react promptly to louder levels.
            rise_deadband = MIC_RISE_DEADBAND_FRAC * _CV_TRAVEL
            if (target - self._mic_angle) >= rise_deadband:
                self._mic_angle = target
        else:
            # Decay: gradual drop toward quieter target / half-mast rest.
            step = max(0.0, MIC_DECAY_PER_S) * dt
            if step <= 0:
                self._mic_angle = target
            else:
                self._mic_angle = max(target, self._mic_angle - step)
            # Snap residual dust to target once we're close enough.
            if abs(self._mic_angle - target) < 0.01 * max(_CV_TRAVEL, 1e-6):
                self._mic_angle = target

        return abs(self._mic_angle - before) > 1e-9

    def note_person(self, seen: bool) -> bool:
        """Step the right antenna up (person) or down toward half mast.

        Returns True if changed.
        """
        before = self._cv_angle
        if seen:
            self._cv_angle = min(MAX_ANGLE, self._cv_angle + CV_STEP)
        else:
            self._cv_angle = max(REST_ANGLE, self._cv_angle - CV_STEP)
        return abs(self._cv_angle - before) > 1e-9

    def flourish_lockon(
        self,
        reachy,
        *,
        sleep: Optional[Callable[[float], None]] = None,
        cycles: int = 2,
        half_s: float = 0.28,
    ) -> None:
        """Sweep both antennas full-up / half-mast a couple of times on lock-on.

        Blocks the patrol thread briefly (sole motor owner — safe). Restores the
        dual-channel mic/CV pose when finished. Best-effort; never raises.
        """
        set_t = getattr(reachy, "set_target", None)
        if not callable(set_t):
            return
        _sleep = sleep if sleep is not None else time.sleep
        n = max(1, int(cycles))
        hold = max(0.08, float(half_s))
        # Full symmetric raise / half-mast rest (mirror convention).
        up = [-MAX_ANGLE, MAX_ANGLE]
        rest = [-REST_ANGLE, REST_ANGLE]
        try:
            for _ in range(n):
                _gated_set_antennas(set_t, up)
                _sleep(hold)
                _gated_set_antennas(set_t, rest)
                _sleep(hold)
        except Exception:
            log.debug("guard antenna lock-on flourish failed (non-fatal)",
                      exc_info=True)
        # Resume dual-channel pose (mic left / CV right).
        self._last_sent = None
        try:
            self.apply(reachy)
        except Exception:
            log.debug("guard antenna restore after flourish failed", exc_info=True)

    def apply(self, reachy) -> bool:
        """``set_target(antennas=pose)`` if the pose differs from last send.

        Best-effort: never raises. Returns True if a command was issued.
        """
        pose = self.pose()
        if self._last_sent is not None and antenna_mod.within_deadband(pose, self._last_sent):
            # Land exactly on rest, stow or full travel once per transition.
            endpoints = (0.0, REST_ANGLE, MAX_ANGLE)
            if not any(abs(new) in endpoints and new != old
                       for new, old in zip(pose, self._last_sent)):
                return False
        set_t = getattr(reachy, "set_target", None)
        if not callable(set_t):
            return False
        try:
            if not _gated_set_antennas(set_t, pose):
                return False
            self._last_sent = list(pose)
            return True
        except Exception:
            log.debug("guard antennas set_target failed (non-fatal)", exc_info=True)
            return False
