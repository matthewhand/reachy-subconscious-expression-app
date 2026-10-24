"""Thinking cue — antenna ponder + optional cached filler while a turn thinks.

Trigger: an accepted (non-noise) user transcript, until first reply audio,
cancel, error, or barge-in. Motion is antennas only (does not pause tracking
or take the #164 animation latch). Filler audio is pre-cached like wake acks
and never synthesised on the hot path.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from ..core import processing_scope as _scope
from ..core import user_settings

log = logging.getLogger("think_cue")

MODES: tuple[str, ...] = ("off", "motion", "motion+sound")
DEFAULTS: dict[str, str] = {
    "device": "motion+sound",
    "lan": "motion+sound",
    "cloud": "off",
}
FILLER_PHRASES: tuple[str, ...] = ("hmm", "one sec", "let me think")
FILLER_MS_ENV = "REACHY_THINK_FILLER_MS"
DEFAULT_FILLER_MS = 1200
REPLY_FILLER_YIELD_S = 0.3
AMPLITUDE_RAD = 0.10
PERIOD_S = 2.8

_lock = threading.Lock()
_active = False
_motion = False
_want_sound = False
_filler_played = False
_reply_started = False
_need_neutral = False
_started_at = 0.0
_last_filler: str | None = None
_lat = None
_clock: Callable[[], float] = time.monotonic
_filler_handle = None
_filler_started_at = 0.0
_filler_duration_s = 0.0


def filler_delay_s() -> float:
    raw = (os.environ.get(FILLER_MS_ENV) or "").strip()
    try:
        ms = float(raw) if raw else float(DEFAULT_FILLER_MS)
    except ValueError:
        ms = float(DEFAULT_FILLER_MS)
    return max(0.0, min(ms, 15_000.0)) / 1000.0


def setting_key(scope: str) -> str:
    return f"think_cue_{scope}"


def resolved_mode(scope: str | None = None) -> str:
    sc = _scope.normalize(scope) or _scope.current()
    raw = user_settings.get(setting_key(sc), DEFAULTS[sc])
    mode = str(raw or DEFAULTS[sc]).strip().lower()
    return mode if mode in MODES else DEFAULTS[sc]


def settings_view() -> dict[str, str]:
    return {
        "device": resolved_mode("device"),
        "lan": resolved_mode("lan"),
        "cloud": resolved_mode("cloud"),
        "scope": _scope.current(),
        "mode": resolved_mode(),
    }


def set_mode(mode: str, scope: str | None = None) -> str:
    sc = _scope.normalize(scope) or _scope.current()
    return user_settings.set_value(setting_key(sc), mode)


def is_active() -> bool:
    with _lock:
        return _active


def motion_active() -> bool:
    with _lock:
        return _active and _motion


def neutral_antennas() -> list[float]:
    return [0.0, 0.0]


def motion_allowed() -> bool:
    """False while asleep, in Statue, sleep-locked, e-stopped, or motors off."""
    try:
        from ..behaviours import estop_latch, sleep_lock
        if sleep_lock.is_locked():
            return False
        if estop_latch.is_latched():
            return False
    except Exception:
        pass
    try:
        from ..core import live_contracts
        snap = live_contracts.read_guardian_state() or {}
        if str(snap.get("state") or "") == "SLEEPING":
            return False
        if snap.get("statue") is True:
            return False
        if snap.get("sleep_locked") is True:
            return False
        if snap.get("motor_estop") is True:
            return False
    except Exception:
        pass
    try:
        from ..subconscious import motor_state as ms
        rec = ms.read_state()
        if isinstance(rec, dict) and rec.get("motors_at_rest") is True:
            return False
    except Exception:
        pass
    return True


def _night_or_quiet() -> bool:
    try:
        from ..audio import night_volume
        return night_volume.status().get("phase") == "night"
    except Exception:
        return False


def filler_allowed() -> bool:
    if _night_or_quiet():
        return False
    try:
        from ..behaviours import sleep_lock
        if sleep_lock.is_locked():
            return False
    except Exception:
        pass
    try:
        from ..core import live_contracts
        snap = live_contracts.read_guardian_state() or {}
        if str(snap.get("state") or "") == "SLEEPING":
            return False
    except Exception:
        pass
    return True


def _mark(lat, name: str) -> None:
    if lat is None:
        return
    fn = getattr(lat, name, None)
    if callable(fn):
        try:
            fn()
        except Exception:
            log.debug("think-cue latency mark %s failed", name, exc_info=True)


def start(lat=None, now: float | None = None) -> bool:
    """Begin the cue for an accepted transcript. False when off or gated."""
    global _active, _motion, _want_sound, _filler_played, _reply_started, _started_at, _lat
    mode = resolved_mode()
    if mode == "off":
        return False
    if not motion_allowed():
        return False
    t = _clock() if now is None else now
    with _lock:
        _active = True
        _motion = mode in ("motion", "motion+sound")
        _want_sound = mode == "motion+sound"
        _filler_played = False
        _reply_started = False
        _started_at = t
        _lat = lat
    _mark(lat, "mark_cue_start")
    log.info("think-cue start mode=%s scope=%s motion=%s sound=%s",
             mode, _scope.current(), _motion, _want_sound)
    return True


def note_first_audio(lat=None, now: float | None = None) -> None:
    global _active, _motion, _reply_started, _need_neutral
    with _lock:
        if _active and _motion:
            _need_neutral = True
        _reply_started = True
        _active = False
        _motion = False
    _mark(lat if lat is not None else _lat, "mark_first_audio")
    log.debug("think-cue stop reason=first_audio")


def cancel(reason: str = "cancel", now: float | None = None) -> None:
    global _active, _motion, _want_sound, _need_neutral
    with _lock:
        was = _active
        if was and _motion:
            _need_neutral = True
        _active = False
        _motion = False
        _want_sound = False
    if was:
        log.info("think-cue stop reason=%s", reason)


def antenna_pose(now: float | None = None) -> Optional[list[float]]:
    """Slow opposing antenna sine, or None when motion is not running."""
    with _lock:
        if not (_active and _motion):
            return None
        t0 = _started_at
    t = (_clock() if now is None else now) - t0
    phase = 2.0 * math.pi * t / PERIOD_S
    a = AMPLITUDE_RAD * math.sin(phase)
    return [a, -a]


def _next_filler() -> str:
    global _last_filler
    choices = [p for p in FILLER_PHRASES if p != _last_filler] or list(FILLER_PHRASES)
    # Rotate through the remaining set so we do not repeat back-to-back.
    idx = 0
    if _last_filler and _last_filler in FILLER_PHRASES:
        idx = (FILLER_PHRASES.index(_last_filler) + 1) % len(FILLER_PHRASES)
        phrase = FILLER_PHRASES[idx]
        if phrase == _last_filler:
            phrase = choices[0]
    else:
        phrase = choices[0]
    _last_filler = phrase
    return phrase


def _ack_voice() -> str:
    try:
        from ..tts.engines import network_configured, resolve_announce_voice
        if network_configured():
            return resolve_announce_voice(engine_id="network", explicit=None) or "default"
        from ..identity.personas import current_persona
        return resolve_announce_voice(
            engine_id="piper", explicit=current_persona().voice) or "default"
    except Exception:
        return "default"


def _cached_filler_wav(phrase: str) -> Optional[Path]:
    try:
        from ..tts import wake_cache
        voice = _ack_voice()
        if wake_cache.get_cached_wav(phrase, voice) is None:
            return None
        return wake_cache.cache_path(phrase, voice)
    except Exception:
        log.debug("think-cue cache lookup failed", exc_info=True)
        return None


def _wav_duration_s(path: Path) -> float:
    try:
        import wave
        with wave.open(str(path), "rb") as wf:
            rate = float(wf.getframerate() or 1)
            return max(0.0, wf.getnframes() / rate)
    except Exception:
        return 0.0


def filler_remaining_s(now: float | None = None) -> float:
    with _lock:
        if _filler_handle is None:
            return 0.0
        t = _clock() if now is None else now
        return max(0.0, _filler_duration_s - (t - _filler_started_at))


def cut_filler() -> None:
    global _filler_handle, _filler_duration_s
    with _lock:
        handle = _filler_handle
        _filler_handle = None
        _filler_duration_s = 0.0
    if handle is not None:
        try:
            handle.kill()
        except Exception:
            log.debug("think-cue cut filler failed", exc_info=True)


def yield_for_reply(
    max_wait_s: float = REPLY_FILLER_YIELD_S,
    now: float | None = None,
    sleep_fn: Callable[[float], object] | None = None,
) -> str:
    """Wait for a short leftover filler, else cut it. ``idle`` / ``wait`` / ``cut``."""
    rem = filler_remaining_s(now)
    if rem <= 0:
        return "idle"
    if rem <= max_wait_s:
        (sleep_fn or time.sleep)(rem)
        return "wait"
    cut_filler()
    return "cut"


def _play_cached_wav(path: Path) -> bool:
    global _filler_handle, _filler_started_at, _filler_duration_s
    try:
        from ..tts.audio_sink import get_sink
        handle = get_sink().play_async(path)
        if handle is None:
            return False
        with _lock:
            _filler_handle = handle
            _filler_started_at = _clock()
            _filler_duration_s = _wav_duration_s(path)
        try:
            handle.wait()
        finally:
            with _lock:
                if _filler_handle is handle:
                    _filler_handle = None
        return True
    except Exception:
        log.debug("think-cue filler play failed", exc_info=True)
        return False


def maybe_play_filler(
    now: float | None = None,
    play_fn: Optional[Callable[[str], object]] = None,
    lat=None,
) -> bool:
    """Play at most one cached filler once the delay has elapsed.

    ``play_fn`` is a test hook (receives the phrase). Production plays a
    pre-cached WAV only — no network synth on this path.
    """
    global _filler_played
    t = _clock() if now is None else now
    with _lock:
        if not _active or _reply_started or _filler_played or not _want_sound:
            return False
        if (t - _started_at) < filler_delay_s():
            return False
    if not filler_allowed():
        return False
    with _lock:
        if not _active or _reply_started or _filler_played:
            return False
        _filler_played = True
        phrase = _next_filler()
    mark_lat = lat if lat is not None else _lat
    if play_fn is not None:
        play_fn(phrase)
        _mark(mark_lat, "mark_filler_played")
        log.info("think-cue filler phrase=%s", phrase)
        return True
    wav = _cached_filler_wav(phrase)
    if wav is None:
        with _lock:
            _filler_played = False
        return False
    with _lock:
        if not _active or _reply_started:
            _filler_played = False
            return False
    ok = _play_cached_wav(wav)
    if ok:
        _mark(mark_lat, "mark_filler_played")
        log.info("think-cue filler phrase=%s", phrase)
    else:
        with _lock:
            _filler_played = False
    return bool(ok)


def apply_antennas(reachy) -> bool:
    """Motor-owner hook: set antennas if the cue is moving them.

    After the cue stops, one tick writes the neutral pose so antennas do
    not sit at the last pondering angle.
    """
    try:
        from ..behaviours import antenna as antenna_mod
        if not antenna_mod.allow_writes():
            return False
    except Exception:
        return False
    global _need_neutral
    pose = antenna_pose()
    with _lock:
        need = _need_neutral
        if need:
            _need_neutral = False
    if pose is None and not need:
        return False
    target = pose if pose is not None else neutral_antennas()
    try:
        reachy.set_target(antennas=target)
        return True
    except Exception:
        log.debug("think-cue set_target antennas failed", exc_info=True)
        return False


def reset_turn_only() -> None:
    """Drop the in-flight turn flags; keep filler rotation."""
    global _active, _motion, _want_sound, _filler_played, _reply_started
    global _need_neutral
    with _lock:
        _active = False
        _motion = False
        _want_sound = False
        _filler_played = False
        _reply_started = False
        _need_neutral = False


def reset_for_tests() -> None:
    global _active, _motion, _want_sound, _filler_played, _reply_started
    global _need_neutral, _started_at, _last_filler, _lat, _clock
    global _filler_handle, _filler_started_at, _filler_duration_s
    _clock = time.monotonic
    with _lock:
        _active = False
        _motion = False
        _want_sound = False
        _filler_played = False
        _reply_started = False
        _need_neutral = False
        _started_at = 0.0
        _last_filler = None
        _lat = None
        _filler_handle = None
        _filler_started_at = 0.0
        _filler_duration_s = 0.0
