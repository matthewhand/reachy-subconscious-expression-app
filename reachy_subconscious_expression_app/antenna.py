"""M69 — antenna-listening idle animation ("cocking an ear").

When the robot is awake and idle (no desire playing) and on wall power
(the M70 ``FeatureProfile.antenna_listening`` flag), one antenna rises in
proportion to the ambient noise level — as if the robot is leaning in to
listen. The antenna is chosen **at random and sticks** until a wake-word (or
similar activity event) resets the choice, so the gesture reads as deliberate
attention rather than a nervous twitch.

This is a *pure controller*. It computes a target antenna pose (two angles in
radians) from the ambient-noise file and hands it back to the caller. It does
**not** import the SDK and does **not** hold the motor lock — the single
motor-owner thread (the subconscious service loop, M1.7) is the only place
allowed to actually command motors, so it is the one that calls
``reachy.set_target(antennas=listener.pose_for_current_noise())``.

Gating (all must hold for the pose to be applied, decided by the caller):
  * the listening toggle is on (default-on, persistent — :func:`enabled`),
  * the active power profile allows it (``profile.antenna_listening``),
  * motors are awake, and
  * nothing is playing (we are in the idle branch of the motor loop).

The toggle is persistent so an operator's "turn the listening animation off"
choice survives a reboot.
"""

from __future__ import annotations

import json
import logging
import os
import random
import time
from pathlib import Path
from typing import List, Optional

from .state_paths import persistent_path

log = logging.getLogger("antenna")

# Two antennas: index 0 = left, 1 = right. ``set_target(antennas=...)`` wants a
# 1-D pair of angles in radians.
LEFT = 0
RIGHT = 1
REST_ANGLE = 0.0  # both antennas down/neutral


# ---- toggle (persistent, default-on) ------------------------------------

# Persistent: an operator's choice to silence the listening animation should
# survive a reboot. File contents: "on" | "off" (missing == on / default).
ANTENNA_LISTENING_FILE: Path = persistent_path(
    "REACHY_ANTENNA_LISTENING_FILE", "antenna-listening"
)


def enabled() -> bool:
    """Whether the antenna-listening animation is enabled. Default-on: a
    missing/malformed file means on."""
    try:
        raw = ANTENNA_LISTENING_FILE.read_text().strip().lower()
    except FileNotFoundError:
        return True
    except Exception:
        log.debug("antenna enabled() read failed", exc_info=True)
        return True
    if raw in ("off", "0", "false", "no"):
        return False
    return True  # "on" / "" / garbage -> default-on


def set_enabled(value: bool) -> None:
    """Persist the toggle. Atomic write (tmp + os.replace)."""
    v = "on" if value else "off"
    ANTENNA_LISTENING_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = ANTENNA_LISTENING_FILE.with_suffix(
        ANTENNA_LISTENING_FILE.suffix + f".tmp.{os.getpid()}"
    )
    tmp.write_text(v)
    os.replace(tmp, ANTENNA_LISTENING_FILE)
    log.info("antenna listening set to %s", v)


# ---- noise -> angle mapping ---------------------------------------------

# Ambient-noise file (M50.1). Stays on /tmp by design (re-published often).
AMBIENT_NOISE_FILE: Path = Path(
    os.environ.get("REACHY_AMBIENT_NOISE_FILE", "/tmp/reachy-ambient-noise.json")
)

# RMS window mapped onto the antenna's travel. rms is 0.0-1.0 but a room
# rarely exceeds ~0.3, so by default we map [0, 0.3] -> [rest, max].
NOISE_FLOOR = float(os.environ.get("REACHY_ANTENNA_NOISE_FLOOR", "0.0"))
NOISE_CEIL = float(os.environ.get("REACHY_ANTENNA_NOISE_CEIL", "0.30"))
# Max raised angle in radians. Conservative so we stay well inside joint limits.
MAX_ANGLE = float(os.environ.get("REACHY_ANTENNA_MAX_ANGLE", "1.0"))
# Treat the ambient file as stale (and hold at rest) after this many seconds.
STALE_AFTER_S = float(os.environ.get("REACHY_ANTENNA_STALE_S", "30"))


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


# ---- the listener controller --------------------------------------------


class AntennaListener:
    """Stateful: owns which antenna is currently "listening".

    Picks a random antenna lazily and *sticks* with it until :meth:`reset`
    (called on a wake-word / activity event). :meth:`pose_for` /
    :meth:`pose_for_current_noise` return the two-element antenna target; the
    chosen antenna rises with noise, the other holds at rest.
    """

    def __init__(self, rng: Optional[random.Random] = None) -> None:
        self._rng = rng or random.Random()
        self._chosen: Optional[int] = None

    @property
    def chosen(self) -> Optional[int]:
        return self._chosen

    def reset(self) -> None:
        """Forget the current antenna so the next pose re-randomises. Call on a
        wake-word or other activity event so the gesture re-anchors."""
        self._chosen = None

    def _ensure_chosen(self) -> int:
        if self._chosen is None:
            self._chosen = self._rng.choice((LEFT, RIGHT))
            log.debug("antenna listener picked %s", "left" if self._chosen == LEFT else "right")
        return self._chosen

    def pose_for(self, rms: Optional[float]) -> List[float]:
        """Two-element antenna target [left, right] for the given avg RMS."""
        idx = self._ensure_chosen()
        angle = noise_to_angle(rms)
        pose = [REST_ANGLE, REST_ANGLE]
        pose[idx] = angle
        return pose

    def pose_for_current_noise(self, now: Optional[float] = None) -> List[float]:
        """Read the live ambient file and return the antenna target."""
        return self.pose_for(_read_avg_rms(now))
