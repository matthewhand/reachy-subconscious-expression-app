"""Thinking cue — one slow head tilt while a turn thinks (#180).

Trigger: end-of-speech for an utterance that will be processed, until first
reply audio, cancel, error, barge-in, noise-reject, or ~15 s timeout.

Motion is a single eased head goto (roll/glance/nod) through the shared
DesiresQueue → subconscious motor owner. The 10 Hz antenna ponder
(``apply_antennas`` / ``set_target`` every tick) is removed so it cannot
come back as a jitter source. Live evidence (2026-10): today's sag/knock
is **not** the ponder (it never started) — antenna torque was released
~0.15 s after each micro_head restore; that hold/release lives in
``behaviours.antenna.ChatAntennaHold``. Antennas and body yaw stay
uncommanded by this cue. Does not pause tracking or take the #164
animation latch.

Filler audio is unchanged: pre-cached wake-ack phrases, never synthesised
on the hot path.
"""
from __future__ import annotations

import logging
import math
import os
import threading
import time
from dataclasses import dataclass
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
# Kept for older tests; the 10 Hz antenna sine is no longer applied.
AMPLITUDE_RAD = 0.10
PERIOD_S = 2.8

THINK_HEAD_PRIMITIVE = "think_head"
WRITER_NAME = "desires_queue"
HEAD_ROLL_MAX_DEG = 6.0
HEAD_PITCH_MAX_DEG = 5.0
HEAD_YAW_MAX_DEG = 8.0
DRIFT_MAX_DEG = 2.0
DRIFT_MIN_S = 4.0
GOTO_MIN_S = 0.6
GOTO_MAX_S = 1.0
LEAVE_MIN_S = 0.4
LEAVE_MAX_S = 0.6
DEFAULT_ROLL_DEG = 5.0
DEFAULT_PITCH_DEG = 4.0
DEFAULT_YAW_DEG = 6.0
DEFAULT_GOTO_S = 0.8
DEFAULT_LEAVE_S = 0.5
DEFAULT_TIMEOUT_S = 15.0
MAX_COMMANDS = 3
ROLL_ENV = "REACHY_THINK_CUE_MAX_ROLL_DEG"
PITCH_ENV = "REACHY_THINK_CUE_MAX_PITCH_DEG"
YAW_ENV = "REACHY_THINK_CUE_MAX_YAW_DEG"
TIMEOUT_ENV = "REACHY_THINK_HEAD_TIMEOUT_S"
GOTO_ENV = "REACHY_THINK_HEAD_GOTO_S"

# Recency-weighted variants: slight roll, glance up/aside, tiny nod.
HEAD_VARIANTS: tuple[dict[str, object], ...] = (
    {"name": "tilt_left", "roll": 1.0, "pitch": 0.15, "yaw": 0.0},
    {"name": "glance_aside", "roll": 0.2, "pitch": -0.45, "yaw": 0.85},
    {"name": "tiny_nod", "roll": 0.0, "pitch": 0.85, "yaw": 0.0},
)


@dataclass(frozen=True)
class HeadTarget:
    variant: str
    phase: str
    roll_deg: float
    pitch_deg: float
    yaw_deg: float
    duration_s: float
    antennas: None = None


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
_enqueue_fn: Callable | None = None
_pending: list[HeadTarget] = []
_hold: HeadTarget | None = None
_last_variant: str | None = None
_commands = 0
_drifted = False
_wrote_enter = False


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


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        v = float(raw)
    except ValueError:
        return default
    if math.isnan(v) or math.isinf(v):
        return default
    return lo if v < lo else hi if v > hi else v


def head_amplitude_deg() -> dict[str, float]:
    return {
        "roll": _env_float(ROLL_ENV, DEFAULT_ROLL_DEG, 0.0, HEAD_ROLL_MAX_DEG),
        "pitch": _env_float(PITCH_ENV, DEFAULT_PITCH_DEG, 0.0, HEAD_PITCH_MAX_DEG),
        "yaw": _env_float(YAW_ENV, DEFAULT_YAW_DEG, 0.0, HEAD_YAW_MAX_DEG),
    }


def goto_duration_s() -> float:
    return _env_float(GOTO_ENV, DEFAULT_GOTO_S, GOTO_MIN_S, GOTO_MAX_S)


def leave_duration_s() -> float:
    return DEFAULT_LEAVE_S


def head_timeout_s() -> float:
    return _env_float(TIMEOUT_ENV, DEFAULT_TIMEOUT_S, 5.0, 30.0)


def head_enabled() -> bool:
    """Head motion follows the live think_cue_{scope} mode (not a second switch)."""
    return resolved_mode() in ("motion", "motion+sound")


def set_enqueue(fn: Callable | None) -> None:
    """Test hook: receive MotionDesire objects instead of the live queue."""
    global _enqueue_fn
    _enqueue_fn = fn


def pick_variant() -> str:
    """Recency-weighted pick. Updates ``_last_variant`` under ``_lock``."""
    global _last_variant
    with _lock:
        names = [str(v["name"]) for v in HEAD_VARIANTS]
        choices = [n for n in names if n != _last_variant] or names
        chosen = choices[0]
        _last_variant = chosen
        return chosen


def head_target_for(variant: str, phase: str) -> HeadTarget:
    spec = next((v for v in HEAD_VARIANTS if v["name"] == variant), HEAD_VARIANTS[0])
    amp = head_amplitude_deg()
    if phase == "leave":
        return HeadTarget(variant, "leave", 0.0, 0.0, 0.0, leave_duration_s())
    if phase == "drift":
        with _lock:
            hold = _hold
        base_r = hold.roll_deg if hold else 0.0
        base_p = hold.pitch_deg if hold else 0.0
        base_y = hold.yaw_deg if hold else 0.0
        # One slow ±2° drift leg; keep the peak under the hard caps.
        dr = max(-DRIFT_MAX_DEG, min(DRIFT_MAX_DEG, 1.2 if base_r >= 0 else -1.2))
        return HeadTarget(
            variant, "drift",
            max(-HEAD_ROLL_MAX_DEG, min(HEAD_ROLL_MAX_DEG, base_r + dr)),
            max(-HEAD_PITCH_MAX_DEG, min(HEAD_PITCH_MAX_DEG, base_p)),
            max(-HEAD_YAW_MAX_DEG, min(HEAD_YAW_MAX_DEG, base_y)),
            DRIFT_MIN_S,
        )
    return HeadTarget(
        variant, "enter",
        float(spec["roll"]) * amp["roll"],
        float(spec["pitch"]) * amp["pitch"],
        float(spec["yaw"]) * amp["yaw"],
        goto_duration_s(),
    )


def pending_head_target() -> HeadTarget | None:
    with _lock:
        return _pending[-1] if _pending else None


def consume_head_target() -> HeadTarget | None:
    with _lock:
        if not _pending:
            return None
        return _pending.pop(0)


def current_head_offset() -> HeadTarget | None:
    """Hold pose the motor owner can compose onto tracking (no extra writer)."""
    with _lock:
        if not (_active and _motion):
            return None
        return _hold


def _set_pending_head_target(target: HeadTarget) -> None:
    with _lock:
        _pending.append(target)


def build_head_matrix(*, yaw: float = 0.0, pitch: float = 0.0,
                      roll: float = 0.0, degrees: bool = True):
    try:
        from reachy_mini.utils import create_head_pose  # type: ignore
        try:
            return create_head_pose(yaw=yaw, pitch=pitch, roll=roll,
                                    degrees=degrees)
        except TypeError:
            return create_head_pose(yaw=yaw, pitch=pitch, degrees=degrees)
    except Exception:
        from ..motion.scale import head_pose
        return head_pose(float(yaw), float(pitch))


def _hard_stop_now() -> bool:
    """True when we must drop the cue with no further motor write (e-stop)."""
    try:
        from ..behaviours import estop_latch
        if estop_latch.is_latched():
            return True
    except Exception:
        pass
    try:
        from ..core import live_contracts
        snap = live_contracts.read_guardian_state() or {}
        if snap.get("motor_estop") is True:
            return True
    except Exception:
        pass
    return False


def _enqueue_head(target: HeadTarget) -> bool:
    global _commands, _wrote_enter
    with _lock:
        if _commands >= MAX_COMMANDS:
            return False
        _commands += 1
    try:
        from ..core.schema import MotionDesire, MotionDesireContext
        desire = MotionDesire(
            source="reaction",
            intent="curious",
            primitives=[THINK_HEAD_PRIMITIVE],
            duration_hint_s=min(6.0, float(target.duration_s)),
            intensity=0.3,
            interruptible=True,
            context=MotionDesireContext(
                tool_call_id=f"think_head:{target.variant}:{target.phase}"),
        )
        fn = _enqueue_fn
        if fn is None:
            from ..core.ephemeral_paths import path_for
            from ..core.queue import DesiresQueue
            fn = DesiresQueue(path=path_for("desires")).enqueue
        fn(desire)
    except Exception:
        with _lock:
            _commands = max(0, _commands - 1)
        log.debug("think-cue enqueue %s failed", target.phase, exc_info=True)
        return False
    with _lock:
        _pending.append(target)
        if target.phase == "enter":
            _wrote_enter = True
    return True


def _issue_leave() -> bool:
    global _hold
    if _hard_stop_now() or not _wrote_enter:
        with _lock:
            _hold = None
        return False
    variant = _last_variant or str(HEAD_VARIANTS[0]["name"])
    target = head_target_for(variant, "leave")
    with _lock:
        _hold = None
    return _enqueue_head(target)


def expire_if_needed(now: float | None = None) -> bool:
    t = _clock() if now is None else now
    with _lock:
        if not _active:
            return False
        t0 = _started_at
    if (t - t0) < head_timeout_s():
        return False
    cancel("timeout", now=t)
    return True


def maybe_advance(now: float | None = None) -> bool:
    """Poll hook for the motor-owner tick: drift or expire, never a pose stream."""
    global _drifted, _hold
    t = _clock() if now is None else now
    if expire_if_needed(now=t):
        return True
    if not is_active():
        return False
    if not motion_allowed():
        if _hard_stop_now():
            cancel("estop", now=t)
        else:
            cancel("gated", now=t)
        return True
    with _lock:
        if not (_active and _motion) or _drifted or _commands >= (MAX_COMMANDS - 1):
            return False
        t0 = _started_at
        variant = _last_variant or str(HEAD_VARIANTS[0]["name"])
    if (t - t0) < DRIFT_MIN_S:
        return False
    target = head_target_for(variant, "drift")
    if not _enqueue_head(target):
        return False
    with _lock:
        _drifted = True
        _hold = target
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


def want_sound() -> bool:
    with _lock:
        return _want_sound


def start(lat=None, now: float | None = None, *, sound: bool | None = None) -> bool:
    """Begin the cue at end-of-speech. False when off or gated.

    ``sound=False`` keeps a head-only cue even when the scope default is
    ``motion+sound`` (Pipecat must not speak the filler over remote audio).
    """
    global _active, _motion, _want_sound, _filler_played, _reply_started
    global _started_at, _lat, _last_variant, _hold, _drifted, _commands
    global _wrote_enter
    mode = resolved_mode()
    if mode == "off":
        return False
    if not motion_allowed():
        return False
    t = _clock() if now is None else now
    with _lock:
        if _active:
            return True
        _active = True
        _motion = mode in ("motion", "motion+sound")
        _want_sound = (mode == "motion+sound") if sound is None else bool(sound)
        _filler_played = False
        _reply_started = False
        _started_at = t
        _lat = lat
        _drifted = False
        _commands = 0
        _wrote_enter = False
        _pending.clear()
    _mark(lat, "mark_cue_start")
    if _motion:
        variant = pick_variant()
        target = head_target_for(variant, "enter")
        with _lock:
            _hold = target
        _enqueue_head(target)
    log.info("think-cue start mode=%s scope=%s motion=%s sound=%s variant=%s",
             mode, _scope.current(), _motion, _want_sound, _last_variant)
    return True


def note_first_audio(lat=None, now: float | None = None) -> None:
    global _active, _motion, _reply_started, _need_neutral
    with _lock:
        was = _active
        want_leave = was and _motion
        _reply_started = True
        _active = False
        _motion = False
        _need_neutral = False
    if want_leave:
        _issue_leave()
    _mark(lat if lat is not None else _lat, "mark_first_audio")
    log.debug("think-cue stop reason=first_audio")


def cancel(reason: str = "cancel", now: float | None = None) -> None:
    global _active, _motion, _want_sound, _need_neutral, _hold
    with _lock:
        was = _active
        want_leave = was and _motion
        _active = False
        _motion = False
        _want_sound = False
        _need_neutral = False
    if was and want_leave and reason != "estop" and not _hard_stop_now():
        _issue_leave()
    elif was:
        with _lock:
            _hold = None
    if was:
        log.info("think-cue stop reason=%s", reason)


def antenna_pose(now: float | None = None) -> Optional[list[float]]:
    """Always None — the 10 Hz antenna ponder was removed (#180 jitter fix)."""
    return None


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
    """No-op. The 10 Hz antenna sine is gone; head motion uses DesiresQueue."""
    return False


def reset_turn_only() -> None:
    """Drop the in-flight turn flags; keep filler / variant rotation."""
    global _active, _motion, _want_sound, _filler_played, _reply_started
    global _need_neutral, _hold, _commands, _drifted, _wrote_enter
    with _lock:
        _active = False
        _motion = False
        _want_sound = False
        _filler_played = False
        _reply_started = False
        _need_neutral = False
        _hold = None
        _commands = 0
        _drifted = False
        _wrote_enter = False
        _pending.clear()


def reset_for_tests() -> None:
    global _active, _motion, _want_sound, _filler_played, _reply_started
    global _need_neutral, _started_at, _last_filler, _lat, _clock
    global _filler_handle, _filler_started_at, _filler_duration_s
    global _enqueue_fn, _hold, _last_variant, _commands, _drifted, _wrote_enter
    _clock = time.monotonic
    _enqueue_fn = None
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
        _hold = None
        _last_variant = None
        _commands = 0
        _drifted = False
        _wrote_enter = False
        _pending.clear()
