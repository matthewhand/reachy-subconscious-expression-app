"""Noise-to-Statue policy (issue #63).

A sustained sound well above the room's ambient level moves an unlocked
SLEEPING Reachy to Statue: rested, motors off, wave detector + wake word
armed. It never energises the motors and never starts a chat — a person saying
a wake word (or waving) still does that.

Pure policy, no I/O of its own except an injectable ambient reader, so it is
unit-testable without audio. The guardian feeds it one RMS value per mic block
(~30 ms, from the always-on wake-word listener's own stream: no second mic
stream and nothing is recorded) and acts when :meth:`NoiseWakePolicy.feed`
returns True.

Env knobs (read at construction; ``enabled`` and ``sensitivity`` are also user
settings — see ``core.user_settings`` — and are re-read live):

* ``REACHY_NOISE_WAKE``            ``on`` (default) | ``off``
* ``REACHY_NOISE_WAKE_MIN_S``      sustained seconds above threshold (2.0)
* ``REACHY_NOISE_WAKE_RATIO``      multiple of the ambient average that counts
                                   as noise (3.0; sensitivity low=5, high=2)
* ``REACHY_NOISE_WAKE_FLOOR``      absolute RMS floor, 0..1 (0.02) so a dead
                                   quiet room doesn't trigger on a tiny click
* ``REACHY_NOISE_WAKE_COOLDOWN_S`` minimum gap between triggers (60)
* ``REACHY_NOISE_WAKE_GAP_S``      a dip shorter than this doesn't break
                                   "sustained" (0.6; speech has pauses)
* ``REACHY_NOISE_WAKE_GRACE_S``    ignore noise this long after falling asleep
                                   (20; the goodbye and its echo)
* ``REACHY_NOISE_WAKE_STALE_S``    ambient file older than this is "unknown"
                                   and the fixed fallback baseline is used (30)
"""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, Optional

log = logging.getLogger("noise-wake")

SENSITIVITY_RATIO = {"low": 5.0, "normal": 3.0, "high": 2.0}
FALLBACK_BASELINE = 0.01     # used when the ambient file is missing / stale


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    return max(lo, min(hi, v))


def env_enabled() -> bool:
    raw = (os.environ.get("REACHY_NOISE_WAKE") or "").strip().lower()
    return raw not in ("0", "off", "false", "no", "disabled")


@dataclass
class NoiseWakeConfig:
    min_s: float = 2.0
    ratio: float = 3.0
    floor: float = 0.02
    cooldown_s: float = 60.0
    gap_s: float = 0.6
    grace_s: float = 20.0
    stale_s: float = 30.0

    @classmethod
    def from_env(cls) -> "NoiseWakeConfig":
        return cls(
            min_s=_env_float("REACHY_NOISE_WAKE_MIN_S", 2.0, 0.3, 60.0),
            ratio=_env_float("REACHY_NOISE_WAKE_RATIO", 3.0, 1.2, 50.0),
            floor=_env_float("REACHY_NOISE_WAKE_FLOOR", 0.02, 0.001, 0.9),
            cooldown_s=_env_float("REACHY_NOISE_WAKE_COOLDOWN_S", 60.0, 1.0, 3600.0),
            gap_s=_env_float("REACHY_NOISE_WAKE_GAP_S", 0.6, 0.0, 10.0),
            grace_s=_env_float("REACHY_NOISE_WAKE_GRACE_S", 20.0, 0.0, 600.0),
            stale_s=_env_float("REACHY_NOISE_WAKE_STALE_S", 30.0, 5.0, 600.0),
        )


def user_enabled() -> bool:
    """Env default, overridden by the voice-settable user setting."""
    try:
        from ..core import user_settings
        v = user_settings.get("noise_wake_enabled")
        if v is not None:
            return bool(v)
    except Exception:  # noqa: BLE001
        log.debug("user_settings read failed", exc_info=True)
    return env_enabled()


def user_ratio(default: float) -> float:
    try:
        from ..core import user_settings
        s = user_settings.get("noise_wake_sensitivity")
        if s in SENSITIVITY_RATIO:
            return SENSITIVITY_RATIO[s]
    except Exception:  # noqa: BLE001
        pass
    return default


def read_ambient(path=None, *, now: Optional[float] = None,
                 stale_s: float = 30.0) -> Optional[float]:
    """Ambient baseline (RMS) from the ambient-noise file, or None when the
    file is missing, unreadable, stale, or ``suppressed`` (a chat owns the mic)."""
    try:
        if path is None:
            from ..audio import ambient_noise
            path = ambient_noise.ambient_noise_file()
        with open(path, encoding="utf-8") as fh:
            d = json.load(fh)
        if d.get("suppressed"):
            return None
        ts = float(d.get("ts") or 0.0)
        t = time.time() if now is None else now
        if t - ts > stale_s:
            return None
        vals = [float(d[k]) for k in ("rms_5min_avg", "rms_30min_avg")
                if d.get(k) is not None]
        return max(vals) if vals else None
    except Exception:  # noqa: BLE001
        return None


# ---- Reachy's own speech is not noise (issue #259) ---------------------------
#
# Speech played by another process (e.g. a spoken status announcement while
# asleep) cannot use the in-process barge signal, so it writes the unix time
# its playback ends to a small marker file. The audio thread checks it through
# a short cache, so the per-block cost is one monotonic read.

OWN_SPEECH_MAX_S = 120.0        # a stale/garbage marker can't deafen for long
_OWN_SPEECH_CACHE_S = 0.25
_own_cache = {"at": None, "until": 0.0}


def own_speech_file():
    from ..core.ephemeral_paths import path_for
    return path_for("own_speech")


def note_own_speech_until(until_epoch: float, path=None) -> bool:
    """Mark "Reachy is speaking until ``until_epoch``". Never raises."""
    try:
        p = path or own_speech_file()
        tmp = p.with_name(p.name + f".tmp.{os.getpid()}")
        tmp.write_text(f"{float(until_epoch):.3f}\n", encoding="utf-8")
        os.replace(tmp, p)
        _own_speech_cache_reset()
        return True
    except Exception:  # noqa: BLE001
        log.debug("own-speech marker write failed", exc_info=True)
        return False


def _own_speech_cache_reset() -> None:
    _own_cache["at"] = None
    _own_cache["until"] = 0.0


def _read_own_speech_until() -> float:
    try:
        return float(own_speech_file().read_text(encoding="utf-8").strip())
    except Exception:  # noqa: BLE001
        return 0.0


def own_speech_active(now: Optional[float] = None) -> bool:
    """True while Reachy's own voice is playing (marker or in-process)."""
    mono = time.monotonic()
    at = _own_cache["at"]
    if at is None or mono - at >= _OWN_SPEECH_CACHE_S:
        _own_cache["until"] = _read_own_speech_until()
        _own_cache["at"] = mono
    t = time.time() if now is None else now
    until = _own_cache["until"]
    if t < until <= t + OWN_SPEECH_MAX_S:
        return True
    try:
        from ..core import barge_signal
        return bool(barge_signal.own_speech_playing())
    except Exception:  # noqa: BLE001
        return False


class NoiseWakePolicy:
    """Decide whether a stream of RMS samples is a sustained noise event."""

    AMBIENT_REFRESH_S = 5.0

    def __init__(self, cfg: Optional[NoiseWakeConfig] = None, *,
                 ambient_fn: Optional[Callable[[], Optional[float]]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.cfg = cfg or NoiseWakeConfig.from_env()
        self._ambient_fn = ambient_fn or (
            lambda: read_ambient(stale_s=self.cfg.stale_s))
        self._clock = clock
        self._above_since: Optional[float] = None
        self._last_above: float = 0.0
        self._last_fire: Optional[float] = None
        self._amb: Optional[float] = None
        self._amb_at: float = -1e9
        self.last_threshold: float = 0.0

    # ---- helpers ---------------------------------------------------------

    def baseline(self, now: float) -> float:
        if now - self._amb_at >= self.AMBIENT_REFRESH_S:
            self._amb_at = now
            try:
                self._amb = self._ambient_fn()
            except Exception:  # noqa: BLE001
                self._amb = None
        return self._amb if self._amb is not None else FALLBACK_BASELINE

    def threshold(self, now: float) -> float:
        ratio = user_ratio(self.cfg.ratio)
        return max(self.cfg.floor, ratio * self.baseline(now))

    def in_cooldown(self, now: float) -> bool:
        return (self._last_fire is not None
                and now - self._last_fire < self.cfg.cooldown_s)

    def reset(self) -> None:
        self._above_since = None
        self._last_above = 0.0

    # ---- the policy ------------------------------------------------------

    def feed(self, rms: float, *, asleep_for_s: float = 1e9,
             now: Optional[float] = None) -> bool:
        """One RMS sample. True once per sustained event (then cooldown)."""
        t = self._clock() if now is None else now
        if asleep_for_s < self.cfg.grace_s or self.in_cooldown(t):
            self.reset()
            return False
        thr = self.threshold(t)
        self.last_threshold = thr
        if rms >= thr:
            if self._above_since is None:
                self._above_since = t
            self._last_above = t
            if t - self._above_since >= self.cfg.min_s:
                self._last_fire = t
                self.reset()
                return True
            return False
        # below threshold: a short dip keeps the run alive, a long one ends it
        if (self._above_since is not None
                and t - self._last_above > self.cfg.gap_s):
            self.reset()
        return False
