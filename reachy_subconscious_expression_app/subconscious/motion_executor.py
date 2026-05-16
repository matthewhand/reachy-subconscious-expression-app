"""Motion executor — turns MotionDesires into actual SDK play_move calls.

Pipeline per desire:
  1. If desire has announce_text, kick off TTS synth in a thread pool now.
  2. Resolve primitive, estimate motion duration.
  3. **TTS headstart**: if motors are at rest AND expected synth latency
     exceeds motion duration by a margin, sleep the difference before waking
     motors. The synth keeps cooking; wake + motion start exactly when synth
     is about to finish, so audio + motion end together.
  4. Otherwise wake motors immediately (if needed) and start motion. Synth
     runs in parallel with motion.
  5. After motion: collect the synth wav (already done in most cases) and
     play it via aplay.
  6. Record actual synth latency in the per-voice EMA tracker so the next
     desire's headstart calc gets more accurate.
"""

from __future__ import annotations

import concurrent.futures
import logging
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional, Protocol

from ..primitives import PrimitiveKind, PrimitiveRegistry
from ..schema import MotionDesire, MotionPlan, desire_to_plan
from ..tts_latency import tracker as _latency_tracker
from . import motor_state

log = logging.getLogger("motion_exec")


# Pool large enough for back-to-back desires + a small queue.
_synth_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="tts-synth",
)

# Margin below which we don't bother delaying wake. Motion + synth race is
# inherently noisy; only delay when the gap is clearly material.
HEADSTART_MIN_MARGIN_S = 0.3
HEADSTART_MAX_DELAY_S = 3.0  # cap so we never stall too long if estimate is wrong


class ReachyLike(Protocol):
    """Subset of the ReachyMini API the executor uses. Lets tests inject a fake."""

    def play_move(self, move: object) -> None: ...


def _resolve_primitive(
    desire: MotionDesire,
    registry: PrimitiveRegistry,
) -> tuple[str, PrimitiveKind] | None:
    """Pick a concrete primitive for this desire. Returns (name, kind) or None."""
    # Tier 2: explicit name in desire.primitives takes priority.
    for cand in desire.primitives:
        if registry.validate_name("dance", cand):
            return (cand, "dance")
        if registry.validate_name("emotion", cand):
            return (cand, "emotion")
        log.warning("desire primitive %r not in registry; skipping", cand)

    # Tier 1: rule-table over (intent, prosody).
    try:
        name = registry.pick_for_intent(desire.intent, desire.prosody)
    except RuntimeError:
        return None
    if registry.validate_name("dance", name):
        return (name, "dance")
    if registry.validate_name("emotion", name):
        return (name, "emotion")
    log.warning("pick_for_intent returned %r which doesn't validate; dropping", name)
    return None


def build_move(name: str, kind: PrimitiveKind):
    """Return the SDK Move object for the named primitive."""
    if kind == "dance":
        from reachy_mini_conversation_app.dance_emotion_moves import DanceQueueMove
        return DanceQueueMove(name)
    if kind == "emotion":
        from reachy_mini.motion.recorded_move import RecordedMoves
        moves = RecordedMoves("pollen-robotics/reachy-mini-emotions-library")
        return moves.get(name)
    raise ValueError(f"unknown kind {kind!r}")


def _safe_write(fn: Callable[..., bool], **kwargs) -> None:
    """Invoke a motor_state writer; swallow + log any failure.

    Motion is the load-bearing thing here; UI state is the cherry on top.
    """
    try:
        fn(**kwargs)
    except Exception:
        log.debug("motor_state write failed (non-fatal)", exc_info=True)


def execute_desire(
    desire: MotionDesire,
    reachy: ReachyLike,
    registry: PrimitiveRegistry,
    *,
    wake_motors_fn: Optional[Callable[[], None]] = None,
    motors_at_rest: bool = False,
    queue_depth: int = 0,
    motor_state_path: Optional[Path] = None,
) -> MotionPlan | None:
    """Resolve + play with TTS parallelism + optional pre-wake headstart.

    Caller passes `wake_motors_fn` (idempotent) and `motors_at_rest`. The
    executor decides WHEN to fire wake_motors_fn so the TTS synth can get
    a headstart if needed.
    """
    if desire.intensity == 0.0 and desire.intent == "calm":
        log.info("calm/0.0 sentinel — no motion executed for desire %s", desire.id)
        return None

    resolution = _resolve_primitive(desire, registry)
    if resolution is None:
        log.warning("desire %s (intent=%s) had no resolvable primitive", desire.id, desire.intent)
        return None
    primitive_name, kind = resolution

    prim = registry.get(primitive_name)
    duration = prim.duration_s if prim else 2.0
    plan = desire_to_plan(desire, chosen_primitive=primitive_name, duration_s=duration)

    # ---- 1. Kick off TTS synth in background, BEFORE motion. ----
    synth_future: Optional[concurrent.futures.Future] = None
    expected_synth_s = 0.0
    voice_key: Optional[str] = None
    synth_started_at: float = 0.0
    if desire.announce_text:
        try:
            from ..tts.engines import get_engine
            engine_id, eng = get_engine(desire.announce_engine)
            voice_key = f"{engine_id}:{desire.announce_voice or 'default'}"
            expected_synth_s = _latency_tracker().estimate(voice_key)
            synth_started_at = time.monotonic()
            captured_text = desire.announce_text
            captured_voice = desire.announce_voice

            def _do_synth():
                try:
                    return eng.synthesize_to_wav(captured_text, voice=captured_voice)
                except Exception:
                    log.exception("synth thread failed")
                    return None

            synth_future = _synth_pool.submit(_do_synth)
            log.info("synth started voice=%s expected~%.2fs", voice_key, expected_synth_s)
        except Exception:
            log.exception("could not start synth in background; will fall back to inline _speak")
            synth_future = None

    # ---- 2. Headstart logic: delay wake if synth >> motion. ----
    headstart_s = 0.0
    if (
        motors_at_rest and wake_motors_fn is not None
        and synth_future is not None
        and expected_synth_s > duration + HEADSTART_MIN_MARGIN_S
    ):
        headstart_s = min(expected_synth_s - duration, HEADSTART_MAX_DELAY_S)
        log.info(
            "TTS headstart: expected synth %.2fs > motion %.2fs; "
            "sleeping %.2fs before wake_motors",
            expected_synth_s, duration, headstart_s,
        )
        time.sleep(headstart_s)

    # ---- 3. Wake motors now (if at rest). ----
    if motors_at_rest and wake_motors_fn is not None:
        try:
            wake_motors_fn()
        except Exception:
            log.exception("wake_motors_fn raised; continuing anyway")
        # Write 1/3: motors just woke up.
        _safe_write(
            motor_state.write_motor_wake,
            queue_depth=queue_depth,
            path=motor_state_path,
        )

    log.info(
        "executing desire %s -> %s/%s intensity=%.2f duration~%.1fs%s",
        desire.id, kind, primitive_name, plan.intensity, plan.duration_s,
        " (+TTS)" if desire.announce_text else "",
    )

    # ---- 4. Play motion. Synth keeps running in parallel. ----
    motion_failed = False
    # Write 2/3: primitive is about to start.
    _safe_write(
        motor_state.write_primitive_start,
        name=primitive_name,
        kind=kind,
        duration_s=plan.duration_s,
        queue_depth=queue_depth,
        path=motor_state_path,
    )
    try:
        move = build_move(primitive_name, kind)
        _notify_watchdog_if_attached(reachy)
        reachy.play_move(move)
    except Exception as e:
        motion_failed = True
        log.exception("play_move failed for %s/%s: %s", kind, primitive_name, e)
        # Cancel any pending synth — no point speaking after a motion failure;
        # presenting audio without the gesture would be confusing.
        if synth_future is not None and not synth_future.done():
            synth_future.cancel()
        # Write 3/3 (failure variant): clear current primitive so UI doesn't
        # show a stuck name. Still bump completed_count; the desire is done.
        _safe_write(
            motor_state.write_primitive_done,
            queue_depth=queue_depth,
            path=motor_state_path,
        )
        return None

    # ---- 5. Finalize TTS: wait for wav (usually already done) + aplay. ----
    if synth_future is not None:
        try:
            wav = synth_future.result(timeout=12)
        except concurrent.futures.TimeoutError:
            log.warning("synth wav not ready after 12s; skipping TTS")
            wav = None
        except Exception:
            log.exception("synth future raised")
            wav = None
        synth_elapsed = time.monotonic() - synth_started_at
        if voice_key:
            _latency_tracker().record(voice_key, synth_elapsed)
        log.info(
            "synth done voice=%s actual=%.2fs (estimate was %.2fs, headstart=%.2fs)",
            voice_key, synth_elapsed, expected_synth_s, headstart_s,
        )
        if wav is not None and Path(wav).exists():
            try:
                from ..tts.engines import AUDIO_DEVICE
                subprocess.run(
                    ["aplay", "-q", "-D", AUDIO_DEVICE, str(wav)],
                    capture_output=True, text=True, timeout=60,
                )
            except Exception:
                log.exception("aplay failed")
        elif desire.announce_text:
            log.warning("no wav produced for desire %s; falling back to inline speak", desire.id)
            _speak(desire.announce_text,
                   engine=desire.announce_engine,
                   voice=desire.announce_voice)

    # Write 3/3 (success): clear current primitive + bump counter.
    _safe_write(
        motor_state.write_primitive_done,
        queue_depth=queue_depth,
        path=motor_state_path,
    )
    log.info("desire %s done", desire.id)
    return plan


def _notify_watchdog_if_attached(reachy: ReachyLike) -> None:
    """If the service attached a watchdog to `reachy`, ping it just before play_move."""
    wd = getattr(reachy, "_subconscious_watchdog", None)
    if wd is not None:
        try:
            wd.note_play_move_commanded()
        except Exception:
            log.debug("watchdog ping failed (non-fatal)", exc_info=True)


def _speak(text: str, *, engine: str | None = None, voice: str | None = None) -> None:
    """Speak via the configured TTS engine (M22). Best-effort; never raises."""
    try:
        from ..tts import speak
        speak(text, engine=engine, voice=voice)
    except Exception:
        log.exception("TTS failed (text=%r)", text[:50])
