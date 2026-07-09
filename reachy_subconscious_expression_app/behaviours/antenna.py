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

from ..core.state_paths import persistent_path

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
    """Whether the antenna-listening animation is enabled. Default-OFF: a
    missing/malformed file means OFF — the operator opts in (from the
    dashboard) to the antennas tracking the room's noise level."""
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

    @property
    def band(self) -> str:
        """The class the antenna is currently committed to (post-debounce)."""
        return self._band

    def reset(self) -> None:
        """Drop back to the listening baseline. Called on a wake / activity
        event so the gesture re-anchors at 50 %."""
        self._band = "silent"
        self._pending = None
        self._pending_n = 0
        self._sent_band = None  # force a motor command on next poll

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
        if committed == self._sent_band:
            return None
        self._sent_band = committed
        return self.pose_for_band(committed)
