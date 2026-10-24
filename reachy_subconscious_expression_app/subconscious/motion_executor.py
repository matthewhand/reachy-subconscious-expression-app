"""Motion executor — turns MotionDesires into actual SDK play_move calls.

Pipeline per desire (single-stage, non-notification, no cache hit):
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

M55.2 / M55.3 fast paths:
  - **Wake-greeting cache hit**: ``announce_text`` matches a phrase that
    the guardian pre-synthesised for the current voice → load the cached
    WAV from disk, skip synth, kick off motion + aplay in lockstep so the
    user hears the greeting the instant motors wake.
  - **Notification-source desire**: ``source`` (or ``context.tool_call_id``)
    indicates the desire originated outside the conversation thread (ha:,
    agent:, mcp:, …). Synth runs to completion FIRST, then motion + aplay
    fire together. Trades a little latency-before-motion for the
    elimination of silent-motion-followed-by-belated-TTS.
"""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Callable, Optional, Protocol

from ..identity.personas import current_persona
from ..expression.primitives import PrimitiveKind, PrimitiveRegistry
from ..core.schema import MotionDesire, MotionPlan, desire_to_plan
from ..tts import wake_cache as _wake_cache
from ..tts.latency import tracker as _latency_tracker
from . import motor_state

log = logging.getLogger("motion_exec")


def _cancel_in_flight_goto(reachy) -> None:
    """Best-effort stop of a previous goto/play so a reset can take the slot."""
    if reachy is None:
        return
    for name in ("cancel_all_goto", "stop_goto", "cancel_goto", "stop_move"):
        fn = getattr(reachy, name, None)
        if not callable(fn):
            continue
        try:
            fn()
            return
        except Exception:
            pass
    head = getattr(reachy, "head", None)
    if head is not None:
        for name in ("cancel_all_goto", "stop_goto"):
            fn = getattr(head, name, None)
            if callable(fn):
                try:
                    fn()
                    return
                except Exception:
                    pass


# Pool large enough for back-to-back desires + a small queue.
_synth_pool = concurrent.futures.ThreadPoolExecutor(
    max_workers=2, thread_name_prefix="tts-synth",
)

# Margin below which we don't bother delaying wake. Motion + synth race is
# inherently noisy; only delay when the gap is clearly material.
HEADSTART_MIN_MARGIN_S = 0.3
HEADSTART_MAX_DELAY_S = 3.0  # cap so we never stall too long if estimate is wrong

# M55.3 — sources that mark a desire as "notification-shaped" (i.e. driven
# by an external event, not a chat-reply or a wake greeting). For these,
# we run synth to completion BEFORE starting motion so the user never sees
# motion-without-voice followed by belated TTS. The chat-reply path stays
# on M22.7's parallel-headstart timing because responsiveness matters more
# than perfect lockstep there.
NOTIFICATION_SOURCES: tuple[str, ...] = (
    "ha:", "agent:", "mcp:", "rss:", "weather:",
    "system:", "remote:", "hermes:",
)

def _notif_tts_first_enabled() -> bool:
    """Read the M55.3 toggle at call-time so tests + operators can flip it
    without reimporting the module. Default ON ("1"). Truthy values:
    ``1`` / ``true`` / ``yes`` / ``on`` (case-insensitive).
    """
    return os.environ.get("REACHY_NOTIF_TTS_FIRST", "1").strip().lower() in (
        "1", "true", "yes", "on",
    )


def _is_notification_source(source: str | None) -> bool:
    """True iff ``source`` looks like an external-notification origin.

    Pure prefix match; safe to call with ``None`` / empty. Used by the
    M55.3 synth-first branch. Whitespace + case tolerant.
    """
    if not source:
        return False
    s = source.strip().lower()
    return any(s.startswith(p) for p in NOTIFICATION_SOURCES)


def _desire_is_notification(desire: MotionDesire) -> bool:
    """Best-effort detector: is THIS desire a notification?

    Checks two places, since the canonical MotionDesire ``source`` field
    is a tight Literal that only accepts ``tool_call``/``reaction``/
    ``ambient``:

      1. ``desire.source`` directly (covers callers that bypass the
         Literal — including the M55 test fixtures).
      2. ``desire.context.tool_call_id`` with the production
         ``notify:<orig-source>`` prefix that ``_build_desire_from_notification``
         stamps on every notification-origin desire.
    """
    if _is_notification_source(getattr(desire, "source", None)):
        return True
    ctx = getattr(desire, "context", None)
    tcid = getattr(ctx, "tool_call_id", None) if ctx else None
    if isinstance(tcid, str) and tcid.startswith("notify:"):
        # Strip the ``notify:`` layer + re-check against the prefix set.
        # `notify:ha:smoke` → `ha:smoke` → matches `ha:` → True.
        inner = tcid[len("notify:"):]
        if _is_notification_source(inner):
            return True
        # Conservative fallback: any `notify:` tool_call_id is a
        # notification, even if the inner origin string is bare (e.g.
        # `notify:unknown`). Matches the spec's intent (notifications get
        # synth-first regardless of which subsystem emitted them).
        return True
    return False


# ---------------------------------------------------------------------------
# M47 — bounded wait-for-silence before spoken announcements.
#
# Before a TTS-bearing desire fires, the executor peeks at the ambient-noise
# contract (wakewords/ambient_noise.py → /tmp/reachy-ambient-noise.json,
# env-relocatable via REACHY_AMBIENT_NOISE_FILE) and, while the room is
# meaningfully louder than its rolling baseline, waits in small sleep steps
# for a quiet moment — then plays REGARDLESS once the cap is hit.
#
# Loudness predicate (both terms must hold):
#   rms_now >  REACHY_ANNOUNCE_LOUD_RATIO * rms_5min_avg   (relative spike)
#   rms_now >= floor                                       (absolute floor)
# where floor is REACHY_ANNOUNCE_LOUD_FLOOR if set, else the contract's own
# published thresholds["quiet"] boundary, else 0.025. The relative term means
# a chronically loud room (high baseline) never starves announcements; the
# floor means a near-silent room can't trigger a wait off a ~0 baseline.
#
# The wait is SKIPPED entirely (pre-M47 behaviour, zero delay) when:
#   - the desire has no announce_text (nothing will be spoken);
#   - desire.interruptible is False. Urgency itself does not reach the
#     executor, but the notification drainer stamps
#     interruptible=(effective_urgency(req, classified) != "critical") on
#     every content desire (notifications/drainer.py), so non-interruptible
#     IS the executor-visible "critical" proxy. Criticals must never be delayed.
#   - the contract is absent, unreadable, malformed, suppressed (conv app
#     owns the mic → rms_now is null), or stale (ts older than
#     ANNOUNCE_AMBIENT_STALE_S). Never delay on missing data.
#
# Env knobs:
#   REACHY_ANNOUNCE_WAIT_S      — hard wait cap, seconds (default 3.0;
#                                 <= 0 disables the wait entirely).
#   REACHY_ANNOUNCE_LOUD_RATIO  — rms_now/rms_5min_avg ratio above which the
#                                 room counts as loud (default 2.0; must be
#                                 > 0, invalid values fall back).
#   REACHY_ANNOUNCE_LOUD_FLOOR  — absolute rms_now floor in [0, 1]
#                                 (default: contract thresholds.quiet,
#                                 else 0.025).
# ---------------------------------------------------------------------------

ANNOUNCE_WAIT_DEFAULT_S = 3.0
ANNOUNCE_LOUD_RATIO_DEFAULT = 2.0
# Mirrors ambient_noise.DEFAULT_THRESHOLDS["quiet"]; only used when the
# contract snapshot doesn't carry its own thresholds and no env override.
ANNOUNCE_LOUD_FLOOR_DEFAULT = 0.025
ANNOUNCE_WAIT_STEP_S = 0.25       # sleep-step granularity — no busy-spin
ANNOUNCE_AMBIENT_STALE_S = 15.0   # 3x the publisher's default 5 s cadence


def _env_float(name: str, default: float) -> float:
    """Parse a float env var; warn + fall back to ``default`` on junk."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("%s=%r invalid; using %s", name, raw, default)
        return default


def _announce_wait_cap_s() -> float:
    """Hard cap on the M47 politeness wait. <= 0 disables the wait."""
    return _env_float("REACHY_ANNOUNCE_WAIT_S", ANNOUNCE_WAIT_DEFAULT_S)


def _announce_loud_ratio() -> float:
    """rms_now / rms_5min_avg ratio above which the room counts as loud."""
    v = _env_float("REACHY_ANNOUNCE_LOUD_RATIO", ANNOUNCE_LOUD_RATIO_DEFAULT)
    if v <= 0:
        log.warning("REACHY_ANNOUNCE_LOUD_RATIO=%r must be > 0; using %s",
                    v, ANNOUNCE_LOUD_RATIO_DEFAULT)
        return ANNOUNCE_LOUD_RATIO_DEFAULT
    return v


def _is_num(v: object) -> bool:
    """True for a real, non-NaN int/float (bool excluded)."""
    return (
        isinstance(v, (int, float))
        and not isinstance(v, bool)
        and v == v  # NaN != NaN
    )


def _read_ambient_snapshot() -> Optional[dict]:
    """Best-effort read of the live ambient-noise contract file.

    Returns the parsed dict, or None on ANY failure (missing file, torn
    read — can't happen with the atomic-write contract, but cheap to
    guard — bad JSON, non-dict payload). None means "no data" and the
    M47 wait degrades to play-immediately.
    """
    try:
        from ..audio.ambient_noise import ambient_noise_file
        data = json.loads(ambient_noise_file().read_text())
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _announce_loud_floor(snap: dict) -> float:
    """Absolute rms_now floor below which the room is never 'loud'.

    Precedence: env REACHY_ANNOUNCE_LOUD_FLOOR > the contract's own
    published thresholds["quiet"] boundary (operator-tuned live via the
    Signals editor) > ANNOUNCE_LOUD_FLOOR_DEFAULT.
    """
    raw = os.environ.get("REACHY_ANNOUNCE_LOUD_FLOOR")
    if raw is not None and raw.strip():
        try:
            v = float(raw)
            if 0.0 <= v <= 1.0:
                return v
            log.warning("REACHY_ANNOUNCE_LOUD_FLOOR=%r outside [0,1]; "
                        "deriving from contract", raw)
        except (TypeError, ValueError):
            log.warning("REACHY_ANNOUNCE_LOUD_FLOOR=%r invalid; "
                        "deriving from contract", raw)
    th = snap.get("thresholds")
    if isinstance(th, dict) and _is_num(th.get("quiet")) and th["quiet"] > 0:
        return float(th["quiet"])
    return ANNOUNCE_LOUD_FLOOR_DEFAULT


def _ambient_is_loud(snap: Optional[dict], *, now: float) -> bool:
    """True iff the contract says the room is meaningfully above baseline.

    Field names per the M50.1 contract: ``ts`` (epoch float at publish),
    ``rms_now`` (last ~500 ms RMS, 0-1, null when suppressed),
    ``rms_5min_avg`` (rolling baseline), ``suppressed`` (conv app owns
    the mic), ``thresholds`` (live classification boundaries).

    Every malformed/missing/stale branch returns False — "not loud" —
    so the M47 wait NEVER delays an announce on bad data.
    """
    if not isinstance(snap, dict):
        return False
    if snap.get("suppressed"):
        return False  # mic owned elsewhere — ambient unknown, don't wait
    ts = snap.get("ts")
    if not _is_num(ts) or now - ts > ANNOUNCE_AMBIENT_STALE_S:
        return False  # stale (publisher dead?) — degrade instantly
    rms = snap.get("rms_now")
    if not _is_num(rms):
        return False
    if rms < _announce_loud_floor(snap):
        return False
    avg = snap.get("rms_5min_avg")
    baseline = float(avg) if (_is_num(avg) and avg > 0) else 0.0
    return rms > _announce_loud_ratio() * baseline


def _wait_for_quiet_before_announce(
    desire: MotionDesire,
    *,
    read_snapshot_fn: Optional[Callable[[], Optional[dict]]] = None,
    sleep_fn: Optional[Callable[[float], None]] = None,
    now_fn: Optional[Callable[[], float]] = None,
) -> float:
    """M47 politeness wait. Returns the seconds actually waited.

    Re-reads the contract every ``ANNOUNCE_WAIT_STEP_S`` sleep step so a
    room that goes quiet mid-wait releases the announce early. All three
    collaborators are injectable for tests (real ``time.sleep`` /
    ``time.time`` / contract-file read in production — the contract's
    ``ts`` is a ``time.time()`` epoch, so staleness must compare against
    the same clock). Never raises into the motor loop.
    """
    try:
        if not desire.announce_text:
            return 0.0
        if not getattr(desire, "interruptible", True):
            # Critical proxy (see module comment): never delay.
            return 0.0
        cap = _announce_wait_cap_s()
        if cap <= 0:
            return 0.0
        read = read_snapshot_fn or _read_ambient_snapshot
        sleep = sleep_fn or time.sleep
        now = now_fn or time.time
        waited = 0.0
        while waited < cap and _ambient_is_loud(read(), now=now()):
            step = min(ANNOUNCE_WAIT_STEP_S, cap - waited)
            if step <= 1e-9:
                break  # float crumbs at the cap — done waiting
            sleep(step)
            waited += step
        if waited:
            log.info(
                "M47 wait-for-silence: held announce %.2fs (cap %.2fs) "
                "for desire %s", waited, cap, desire.id,
            )
        return waited
    except Exception:
        log.debug("M47 wait-for-silence failed (non-fatal; playing now)",
                  exc_info=True)
        return 0.0


def _chat_is_live() -> bool:
    """True while the guardian is in a conversation state (issue #77).

    Used so ``stand_up_straight`` does not snap ``body_yaw=0`` mid-chat.
    Missing/unreadable contract reads as not-in-chat (legacy square-up).
    """
    try:
        from ..core.live_contracts import read_guardian_state
        snap = read_guardian_state() or {}
        st = str(snap.get("state") or "").upper()
        return st in {"LISTENING", "THINKING", "SPEAKING", "MUTED"}
    except Exception:
        return False


def _execute_think_head(
    desire: MotionDesire,
    reachy: ReachyLike,
    *,
    wake_motors_fn: Optional[Callable[[], None]] = None,
    motors_at_rest: bool = False,
    queue_depth: int = 0,
    motor_state_path: Optional[Path] = None,
) -> MotionPlan | None:
    """#180 — one interpolated head goto; antennas and body yaw uncommanded."""
    from ..expression import think_cue
    if reachy is None:
        think_cue.consume_head_target()
        return None
    if not think_cue.motion_allowed():
        think_cue.consume_head_target()
        return None
    target = think_cue.consume_head_target()
    if target is None:
        return None
    if motors_at_rest and wake_motors_fn is not None:
        try:
            wake_motors_fn()
        except Exception:
            log.debug("think-head wake failed (non-fatal)", exc_info=True)
        _safe_write(
            motor_state.write_motor_wake,
            queue_depth=queue_depth,
            path=motor_state_path,
        )
    pose = think_cue.build_head_matrix(
        yaw=target.yaw_deg, pitch=target.pitch_deg, roll=target.roll_deg)
    try:
        reachy.goto_target(head=pose, duration=float(target.duration_s),
                           body_yaw=None)
    except Exception:
        log.debug("think-head goto failed (non-fatal)", exc_info=True)
        return None
    log.info("think-head %s variant=%s roll=%.1f pitch=%.1f yaw=%.1f dur=%.2f",
             target.phase, target.variant, target.roll_deg, target.pitch_deg,
             target.yaw_deg, target.duration_s)
    return None


def _execute_micro_head(
    desire: MotionDesire,
    reachy: ReachyLike,
    *,
    wake_motors_fn: Optional[Callable[[], None]] = None,
    motors_at_rest: bool = False,
    queue_depth: int = 0,
    motor_state_path: Optional[Path] = None,
) -> MotionPlan | None:
    """Issue #77 — small head-only nod; never antennas, never body yaw."""
    from ..motion.micro import MICRO_HEAD_PRIMITIVE, MICRO_HEAD_DURATION_S, MicroHeadMove
    from ..motion.playback import play_move, prepare_move, rest_from_reachy
    from ..motion.scale import antenna_scale_for

    if reachy is None:
        return None
    if motors_at_rest and wake_motors_fn is not None:
        try:
            wake_motors_fn()
        except Exception:
            log.exception("wake_motors_fn raised; continuing anyway")
        _safe_write(
            motor_state.write_motor_wake,
            queue_depth=queue_depth,
            path=motor_state_path,
        )
    duration = float(MICRO_HEAD_DURATION_S)
    plan = desire_to_plan(desire, chosen_primitive=MICRO_HEAD_PRIMITIVE,
                          duration_s=duration)
    _safe_write(
        motor_state.write_primitive_start,
        name=MICRO_HEAD_PRIMITIVE,
        kind="emotion",
        duration_s=duration,
        queue_depth=queue_depth,
        path=motor_state_path,
    )
    try:
        move = prepare_move(
            MicroHeadMove(),
            intensity=float(getattr(desire, "intensity", 0.2) or 0.2),
            antenna_scale=antenna_scale_for(desire),
            rest=rest_from_reachy(reachy),
        )
        _notify_watchdog_if_attached(reachy)
        play_move(reachy, move, sound=False)
    except Exception:
        log.debug("micro_head play failed (non-fatal)", exc_info=True)
        _safe_write(
            motor_state.write_primitive_done,
            queue_depth=queue_depth,
            path=motor_state_path,
        )
        return None
    _safe_write(
        motor_state.write_primitive_done,
        queue_depth=queue_depth,
        path=motor_state_path,
    )
    return plan


def _persona_voice_or_none() -> str | None:
    """Resolve the current persona's TTS voice, swallowing every failure.

    Used by the wake-cache lookup so a missing or unreadable persona file
    just disables the cache fast-path (the executor falls through to normal
    synth) rather than raising mid-execute.
    """
    try:
        return current_persona().voice
    except Exception:
        log.debug("could not resolve current persona voice", exc_info=True)
        return None


class ReachyLike(Protocol):
    """Subset of the ReachyMini API the executor uses. Lets tests inject a fake."""

    def play_move(self, move: object) -> None: ...


def _resolve_primitive(
    desire: MotionDesire,
    registry: PrimitiveRegistry,
) -> tuple[str, PrimitiveKind] | None:
    """Pick a concrete primitive for this desire. Returns (name, kind) or None.

    Used by the single-stage path AND as the fallback when M20.13 sequence
    resolution returns empty (e.g. desire.primitives is empty and the
    intent-table picker has to fire).
    """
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


def _resolve_primitive_sequence(
    desire: MotionDesire,
    registry: PrimitiveRegistry,
) -> list[tuple[str, PrimitiveKind]]:
    """M20.13 — resolve the FULL primitive list on `desire` in order.

    Returns a list of (name, kind) pairs preserving the desire's order, with
    any unknown names skipped (and warn-logged). When the desire's list is
    empty, falls back to `_resolve_primitive` so the single-stage rule-table
    path still works for non-notification desires.

    Note: this does NOT enforce adjacent-dedupe — the builder side
    (`_build_content_primitive_sequence` in notifications.py) is responsible
    for the diversity guard. Doing it here too would risk silently dropping
    a deliberately repeated stage some future caller might want.
    """
    out: list[tuple[str, PrimitiveKind]] = []
    for cand in desire.primitives:
        if registry.validate_name("dance", cand):
            out.append((cand, "dance"))
        elif registry.validate_name("emotion", cand):
            out.append((cand, "emotion"))
        else:
            log.warning("desire primitive %r not in registry; skipping", cand)
    if out:
        return out
    # No explicit names resolved → fall back to the single-stage picker so
    # legacy desires that left `primitives=[]` still play something.
    single = _resolve_primitive(desire, registry)
    return [single] if single else []


_EMOTIONS_DATASET = "pollen-robotics/reachy-mini-emotions-library"
# Issue #54 — one RecordedMoves per dataset (it scans the whole snapshot on
# construction; building one per emotion play was pure overhead).
_recorded_moves_cache: dict[str, object] = {}


def build_move(name: str, kind: PrimitiveKind):
    """Return the SDK Move object for the named primitive."""
    # Compat: reachy_mini >=1.8 imports huggingface_hub.errors.
    # LocalEntryNotFoundError at module import. Applied for dances too — the
    # vendor dance_emotion_moves module imports RecordedMoves at import time.
    try:
        from ..expression.hf_hub_compat import ensure_local_entry_not_found
        ensure_local_entry_not_found()
    except Exception:
        pass
    if kind == "dance":
        from reachy_mini_conversation_app.dance_emotion_moves import DanceQueueMove
        return DanceQueueMove(name)
    if kind == "emotion":
        moves = _recorded_moves_cache.get(_EMOTIONS_DATASET)
        if moves is None:
            from reachy_mini.motion.recorded_move import RecordedMoves
            moves = RecordedMoves(_EMOTIONS_DATASET)
            _recorded_moves_cache[_EMOTIONS_DATASET] = moves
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


def _instructions_for(desire: MotionDesire) -> str | None:
    """Effective TTS stage-direction for this desire (M28 extension).

    Best-effort: a broken resolve must never block speech — the instructions
    are flavour, the utterance is the payload.
    """
    try:
        from ..tts.engines import resolve_instructions
        return resolve_instructions(desire.announce_instructions, desire.prosody)
    except Exception:
        log.debug("resolve_instructions failed (non-fatal)", exc_info=True)
        return None


def _tts_master_on() -> bool:
    """Whether the WIP subconscious TTS gate allows speech (default OFF)."""
    try:
        from ..tts.gate import enabled as tts_enabled
        return bool(tts_enabled())
    except Exception:
        return False  # fail closed — WIP default is silent


def _max_volume_for_urgent() -> None:
    """Snap ALSA PCM to 100% + unmute. Urgent announces must not play into a
    sleep-fade or SFX mute-all latch (those leave the speaker at 0%)."""
    try:
        from ..audio.volume import VolumeController
        VolumeController().restore_full()
        log.info("urgent broadcast: PCM 100% unmute")
    except Exception:
        log.debug("urgent broadcast volume restore failed", exc_info=True)


def _speak_only(desire: MotionDesire) -> MotionPlan | None:
    """M86.2 — speak ``announce_text`` with ZERO motor work (guard-paused path).

    Used when ``execute_desire`` is called with ``tts_only=True`` (the
    subconscious is motor-paused because the guard patrol owns the motors).
    Honours the wake-greeting cache fast-path (so a cached self-announce still
    plays instantly) and the desire's engine/voice, then plays the wav
    blocking. Touches NO ``reachy`` method and writes no motor_state. A desire
    with no ``announce_text`` is a no-op (returns None) — there is nothing to
    say and we must not move. Never raises; TTS is best-effort.

    Returns None always (the run loop ignores the return value on this path;
    a MotionPlan would require a non-empty primitive_name, which there isn't).
    """
    if not desire.announce_text:
        log.debug("tts_only desire %s has no announce_text — skipping (no motion)",
                  desire.id)
        return None
    urgent = bool(getattr(desire, "urgent_broadcast", False))
    if urgent:
        _max_volume_for_urgent()
    if not urgent and not _tts_master_on():
        log.info("tts_only desire %s suppressed (tts master gate OFF/WIP)",
                 desire.id)
        return None

    wav: Path | str | None = None
    instructions = _instructions_for(desire)
    eff_voice = desire.announce_voice
    try:
        from ..tts.engines import get_engine, resolve_announce_voice
        engine_id, eng = get_engine(desire.announce_engine)
        eff_voice = resolve_announce_voice(
            engine_id=engine_id, explicit=desire.announce_voice,
        )

        # Wake-cache fast path (M55.2): a pre-synthesised self-announce still
        # plays instantly even while paused. Keyed on the effective voice.
        cache_voice = eff_voice or _persona_voice_or_none()
        if cache_voice and engine_id in {"piper", "network"}:
            cached_bytes = _wake_cache.get_cached_wav(desire.announce_text, cache_voice)
            if cached_bytes is not None:
                wav = _wake_cache.cache_path(desire.announce_text, cache_voice)
                log.info("tts_only wake-cache HIT text=%r voice=%s",
                         desire.announce_text, cache_voice)

        if wav is None:
            wav = eng.synthesize_to_wav(
                desire.announce_text, voice=eff_voice,
                instructions=instructions,
            )
    except Exception:
        log.exception("tts_only synth failed for desire %s; inline-speak fallback",
                      desire.id)
        wav = None

    log.info("executing tts_only desire %s (announce only, no motion)", desire.id)
    if wav is not None and Path(wav).exists():
        try:
            from ..tts.audio_sink import get_sink
            get_sink().play_blocking(wav)
            return None
        except Exception:
            log.exception("tts_only play_blocking failed; inline-speak fallback")
    # Fallback: inline speak (also covers synth failure / missing wav).
    _speak(desire.announce_text,
           engine=desire.announce_engine,
           voice=eff_voice,
           instructions=instructions)
    return None


def execute_desire(
    desire: MotionDesire,
    reachy: ReachyLike,
    registry: PrimitiveRegistry,
    *,
    wake_motors_fn: Optional[Callable[[], None]] = None,
    motors_at_rest: bool = False,
    queue_depth: int = 0,
    motor_state_path: Optional[Path] = None,
    tts_only: bool = False,
    announce_wait_read_fn: Optional[Callable[[], Optional[dict]]] = None,
    announce_wait_sleep_fn: Optional[Callable[[float], None]] = None,
    announce_wait_now_fn: Optional[Callable[[], float]] = None,
) -> MotionPlan | None:
    """Resolve + play with TTS parallelism + optional pre-wake headstart.

    Caller passes `wake_motors_fn` (idempotent) and `motors_at_rest`. The
    executor decides WHEN to fire wake_motors_fn so the TTS synth can get
    a headstart if needed.

    M86.2 — ``tts_only``: when True the executor performs NO motor work at all
    (no ``build_move`` / ``play_move`` / ``set_target``, no watchdog ping, no
    wake_motors_fn, no motor_state primitive writes) but STILL synthesises +
    speaks ``announce_text`` if present. The guardian sets this for every
    subconscious desire while guard mode owns the motors (the patrol thread is
    the SOLE motor driver), so the guard enter/exit announces — and any other
    queued desire — speak without the subconscious fighting a patrol pan for
    the shared handle. Default False => byte-for-byte unchanged.

    M47 — ``announce_wait_read_fn`` / ``announce_wait_sleep_fn`` /
    ``announce_wait_now_fn``: test seams for the bounded wait-for-silence
    that precedes any TTS-bearing desire (see
    :func:`_wait_for_quiet_before_announce`). None (the default) wires the
    live ambient-noise contract reader and the real clock.
    """
    if desire.intensity == 0.0 and desire.intent == "calm":
        log.info("calm/0.0 sentinel — no motion executed for desire %s", desire.id)
        return None

    urgent = bool(getattr(desire, "urgent_broadcast", False))
    paused_media = False
    if urgent:
        _max_volume_for_urgent()
        try:
            from ..integrations.urgent_media import pause_if_playing
            paused_media = pause_if_playing()
        except Exception:
            log.debug("urgent media pause failed (non-fatal)", exc_info=True)
    try:
        return _execute_desire_body(
            desire, reachy, registry,
            wake_motors_fn=wake_motors_fn,
            motors_at_rest=motors_at_rest,
            queue_depth=queue_depth,
            motor_state_path=motor_state_path,
            tts_only=tts_only,
            announce_wait_read_fn=announce_wait_read_fn,
            announce_wait_sleep_fn=announce_wait_sleep_fn,
            announce_wait_now_fn=announce_wait_now_fn,
        )
    finally:
        if urgent:
            try:
                from ..integrations.urgent_media import resume_if_paused
                resume_if_paused(paused_media)
            except Exception:
                log.debug("urgent media resume failed (non-fatal)", exc_info=True)


def _execute_desire_body(
    desire: MotionDesire,
    reachy: ReachyLike,
    registry: PrimitiveRegistry,
    *,
    wake_motors_fn: Optional[Callable[[], None]] = None,
    motors_at_rest: bool = False,
    queue_depth: int = 0,
    motor_state_path: Optional[Path] = None,
    tts_only: bool = False,
    announce_wait_read_fn: Optional[Callable[[], Optional[dict]]] = None,
    announce_wait_sleep_fn: Optional[Callable[[float], None]] = None,
    announce_wait_now_fn: Optional[Callable[[], float]] = None,
) -> MotionPlan | None:
    # M47 — politeness wait: hold a SPOKEN desire while the room is loud
    # (bounded ≤ REACHY_ANNOUNCE_WAIT_S, default 3 s; skipped for
    # non-interruptible/critical desires and on any missing/stale ambient
    # data). Sits ABOVE the tts_only fork so both the guard-paused speak
    # path and the full motion pipeline get the same courtesy. The three
    # *_fn kwargs are test seams; production callers pass none and get
    # the live contract reader + real clock.
    _wait_for_quiet_before_announce(
        desire,
        read_snapshot_fn=announce_wait_read_fn,
        sleep_fn=announce_wait_sleep_fn,
        now_fn=announce_wait_now_fn,
    )

    # M86.2 — motor-paused (guard mode): the patrol thread is the sole motor
    # driver, so this desire must not touch motors. Speak the announce (if any)
    # and return WITHOUT resolving/playing any primitive. Routed to a dedicated
    # synth+speak helper so the whole motion pipeline below stays untouched for
    # the normal path.
    if tts_only:
        return _speak_only(desire)

    # Special case: neutral_pose is a marker for "reset head to level" without
    # playing a recorded primitive. Direct head motion via goto_pose.
    if "neutral_pose" in desire.primitives:
        if reachy is not None:
            try:
                from reachy_mini.utils import create_head_pose
                from ..core.motor_nudge import write_pose, zero_pose
                write_pose(zero_pose())
                pose = create_head_pose(pitch=0.0, yaw=0.0, degrees=True)
                _cancel_in_flight_goto(reachy)
                try:
                    # body_yaw=None: level the head, keep the torso (#54).
                    reachy.goto_target(head=pose, duration=0.8, body_yaw=None)
                except Exception:
                    head = getattr(reachy, "head", None)
                    if head is not None and hasattr(head, "goto_pose"):
                        head.goto_pose(pose, duration_s=0.8)
                    else:
                        raise
                if wake_motors_fn:
                    wake_motors_fn()
                log.info("neutral_pose: head reset to level")
                return None
            except Exception:
                log.warning("neutral_pose reset failed (non-fatal)", exc_info=True)
                return None
        return None

    # Special case: stand_up_straight is a marker for "assume the neutral guard
    # posture NOW" — head UP, antennas raised slightly, facing forward — using
    # the operator's configured angles (guard.settings). Same posture the patrol
    # squares to at centre, exposed as a manual control. Direct motion, no
    # recorded primitive — and like neutral_pose it is deliberately NOT logged
    # to the activity diary (operator reset, not an expression).
    if "nudge_pose" in desire.primitives:
        if reachy is not None:
            try:
                import math
                from reachy_mini.utils import create_head_pose
                from ..core.motor_nudge import (
                    antennas_only_goto_kwargs,
                    antennas_to_sdk,
                    is_antenna_joint,
                    read_last_joint,
                    read_pose,
                    world_look_yaw_deg,
                )
                from ..behaviours import antenna as antenna_mod
                pose = read_pose()
                joint = read_last_joint()
                # Antenna-only: omit head + body_yaw so Stewart platform stays put.
                if is_antenna_joint(joint):
                    if not antenna_mod.allow_writes():
                        log.info("nudge_pose antenna skipped — antenna writes off")
                        return None
                    _kw = antennas_only_goto_kwargs(pose, duration=0.5)
                else:
                    look_yaw = world_look_yaw_deg(pose)
                    try:
                        head = create_head_pose(
                            pitch=pose["head_pitch"], yaw=look_yaw,
                            roll=pose["head_roll"], degrees=True)
                    except TypeError:
                        head = create_head_pose(
                            pitch=pose["head_pitch"], yaw=look_yaw,
                            degrees=True)
                    _kw = {
                        "head": head,
                        "body_yaw": math.radians(pose["body_yaw"]),
                        "duration": 0.5,
                    }
                    if antenna_mod.allow_writes():
                        _kw["antennas"] = antennas_to_sdk(pose)
                reachy.goto_target(**_kw)
                if wake_motors_fn:
                    wake_motors_fn()
                log.info("nudge_pose applied joint=%s %s", joint, pose)
                return None
            except Exception:
                log.warning("nudge_pose failed (non-fatal)", exc_info=True)
                return None
        return None

    if "stand_up_straight" in desire.primitives:
        if reachy is not None:
            try:
                from reachy_mini.utils import create_head_pose
                from ..guard import settings as gs
                a = gs.neutral_antenna_angle()
                # head pitch up (degrees; 0 = level) + symmetric antenna splay
                # [-a, +a] + facing forward (yaw 0) — one atomic goto_target.
                pose = create_head_pose(pitch=gs.neutral_head_up(), degrees=True)
                from ..behaviours import antenna as antenna_mod
                _kw = {"head": pose, "duration": 1.0}
                # Issue #77: during chat the torso is the tracker's; don't
                # snap body_yaw=0 (SDK None = keep current).
                _kw["body_yaw"] = None if _chat_is_live() else 0.0
                if antenna_mod.allow_writes():
                    _kw["antennas"] = [-a, a]
                reachy.goto_target(**_kw)
                if wake_motors_fn:
                    wake_motors_fn()
                log.info("stand_up_straight: neutral posture applied")
                return None
            except Exception:
                log.debug("stand_up_straight failed (non-fatal)", exc_info=True)
                return None
        return None

    from ..expression.think_cue import THINK_HEAD_PRIMITIVE
    if THINK_HEAD_PRIMITIVE in desire.primitives:
        return _execute_think_head(
            desire, reachy,
            wake_motors_fn=wake_motors_fn,
            motors_at_rest=motors_at_rest,
            queue_depth=queue_depth,
            motor_state_path=motor_state_path,
        )

    from ..motion.micro import MICRO_HEAD_PRIMITIVE
    if MICRO_HEAD_PRIMITIVE in desire.primitives:
        return _execute_micro_head(
            desire, reachy,
            wake_motors_fn=wake_motors_fn,
            motors_at_rest=motors_at_rest,
            queue_depth=queue_depth,
            motor_state_path=motor_state_path,
        )

    # M20.13 — resolve the FULL primitive list. When >1, we play each stage
    # sequentially with TTS aplay running in parallel from stage 1 onward
    # so the body looks alive for the duration of the announcement. When
    # ==1 (the legacy path, also used for non-notification desires), the
    # behaviour is identical to pre-M20.13: motion → aplay sequential.
    sequence = _resolve_primitive_sequence(desire, registry)
    if not sequence:
        log.warning("desire %s (intent=%s) had no resolvable primitive", desire.id, desire.intent)
        return None
    primitive_name, kind = sequence[0]

    prim = registry.get(primitive_name)
    duration = prim.duration_s if prim else 2.0
    # Total motion budget across all stages — drives the TTS-headstart calc
    # so the FIRST stage starts close to when synth finishes (rather than
    # the whole sequence finishing before audio begins).
    total_motion_s = 0.0
    for n, _k in sequence:
        p = registry.get(n)
        total_motion_s += (p.duration_s if p else 2.0)
    plan = desire_to_plan(desire, chosen_primitive=primitive_name, duration_s=duration)

    # ---- 1. Kick off TTS synth (or short-circuit via the wake cache). ----
    synth_future: Optional[concurrent.futures.Future] = None
    expected_synth_s = 0.0
    voice_key: Optional[str] = None
    synth_started_at: float = 0.0
    # M55.2 — wake-greeting cache hit: ``announce_text`` was pre-synthesised
    # under the current persona's voice by the guardian's startup worker.
    # When this fires we resolve the cached WAV to a ready Future BEFORE
    # the headstart calc so the executor sees "synth already done" + skips
    # the wake-delay sleep entirely.
    cache_hit_wav_path: Optional[Path] = None
    # M55.3 — notification-source desires want synth-then-motion ordering
    # instead of M22.7's parallel-headstart. Decided up-front so the
    # downstream branches stay readable.
    # WIP master gate: when TTS is off, strip announce so motion still plays
    # but no synth/playback runs (voices don't match the conversation agent).
    # High/critical notifies always speak — they must be audible.
    urgent = bool(getattr(desire, "urgent_broadcast", False))
    announce_text = desire.announce_text if (_tts_master_on() or urgent) else None
    if desire.announce_text and announce_text is None:
        log.info("desire %s announce suppressed (tts master gate OFF/WIP)",
                 desire.id)
    if urgent:
        _max_volume_for_urgent()

    notif_synth_first = (
        bool(announce_text)
        and _notif_tts_first_enabled()
        and _desire_is_notification(desire)
    )

    if announce_text:
        try:
            from ..tts.engines import get_engine
            from ..tts.engines import resolve_announce_voice
            engine_id, eng = get_engine(desire.announce_engine)
            eff_voice = resolve_announce_voice(
                engine_id=engine_id, explicit=desire.announce_voice,
            )
            voice_key = f"{engine_id}:{eff_voice or 'default'}"
            expected_synth_s = _latency_tracker().estimate(voice_key)

            # M55.2 — try the wake-greeting cache first. Only applies when
            # the executor's voice matches the cached voice (different voice
            # = different waveform; falls through to live synth). The lookup
            # is keyed on the EFFECTIVE voice (persona map / resolve).
            cache_voice = eff_voice or _persona_voice_or_none()
            if cache_voice and engine_id in {"piper", "network"}:
                cached_bytes = _wake_cache.get_cached_wav(
                    desire.announce_text, cache_voice,
                )
                if cached_bytes is not None:
                    # Materialise back to a Path so the rest of the executor
                    # (which feeds `wav` to ``aplay``) doesn't need a
                    # special bytes branch. The cache module guarantees the
                    # disk file exists when the in-memory hit returns.
                    cache_hit_wav_path = _wake_cache.cache_path(
                        desire.announce_text, cache_voice,
                    )
                    log.info(
                        "wake-cache HIT text=%r voice=%s (skipping synth)",
                        desire.announce_text, cache_voice,
                    )

            synth_started_at = time.monotonic()
            captured_text = desire.announce_text
            captured_voice = eff_voice
            captured_instructions = _instructions_for(desire)

            if cache_hit_wav_path is not None:
                # Build a pre-completed Future holding the cached path so
                # the existing collect logic (synth_future.result(...))
                # works unchanged downstream. expected_synth_s = 0 disables
                # the headstart delay.
                f: concurrent.futures.Future = concurrent.futures.Future()
                f.set_result(cache_hit_wav_path)
                synth_future = f
                expected_synth_s = 0.0
            else:
                def _do_synth():
                    try:
                        return eng.synthesize_to_wav(captured_text, voice=captured_voice,
                                                     instructions=captured_instructions)
                    except Exception:
                        log.exception("synth thread failed")
                        return None

                if notif_synth_first:
                    # M55.3 — block here so motion + aplay start in lockstep
                    # once the wav is in hand. We DON'T use the thread pool
                    # because there's no parallelism to exploit; running on
                    # the executor thread keeps the sequencing obvious.
                    log.info(
                        "M55.3 notif synth-first: voice=%s expected~%.2fs "
                        "(motion will wait)",
                        voice_key, expected_synth_s,
                    )
                    wav_path = _do_synth()
                    f = concurrent.futures.Future()
                    f.set_result(wav_path)
                    synth_future = f
                else:
                    synth_future = _synth_pool.submit(_do_synth)
                    log.info("synth started voice=%s expected~%.2fs",
                             voice_key, expected_synth_s)
        except Exception:
            log.exception("could not start synth in background; will fall back to inline _speak")
            synth_future = None

    # ---- 2. Headstart logic: delay wake if synth >> motion. ----
    # M20.13 — compare expected synth against TOTAL motion (sum across all
    # stages), not just stage 1. With a 3-stage sequence the body is busy
    # for ~6s; we should only delay wake if synth would still outrun the
    # whole sequence by a clear margin.
    headstart_s = 0.0
    if (
        motors_at_rest and wake_motors_fn is not None
        and synth_future is not None
        and expected_synth_s > total_motion_s + HEADSTART_MIN_MARGIN_S
    ):
        headstart_s = min(expected_synth_s - total_motion_s, HEADSTART_MAX_DELAY_S)
        log.info(
            "TTS headstart: expected synth %.2fs > motion %.2fs (total across %d stages); "
            "sleeping %.2fs before wake_motors",
            expected_synth_s, total_motion_s, len(sequence), headstart_s,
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
        "executing desire %s -> %s/%s intensity=%.2f duration~%.1fs%s%s",
        desire.id, kind, primitive_name, plan.intensity, plan.duration_s,
        " (+TTS)" if announce_text else "",
        f" (+{len(sequence) - 1} more stage{'s' if len(sequence) > 2 else ''})"
            if len(sequence) > 1 else "",
    )

    # ---- 4. Play motion. ----
    # Single-stage path: keep the historical behaviour byte-for-byte (motion
    # blocks, THEN aplay blocks). The multi-stage path below restarts aplay
    # in parallel so the body looks alive while audio plays.
    single_stage = (len(sequence) == 1)

    from ..tts.audio_sink import PlaybackHandle
    aplay_proc: PlaybackHandle | None = None
    wav: Path | str | None = None
    aplay_started = False  # set once we've spawned aplay (multi-stage path)

    def _start_aplay_if_ready() -> None:
        """Spawn aplay if we have a wav, haven't already started it, and the
        wav is still on disk. Idempotent — safe to call after every stage."""
        nonlocal aplay_proc, aplay_started
        if aplay_started or wav is None:
            return
        if not Path(wav).exists():
            return
        try:
            from ..tts.audio_sink import get_sink
            aplay_proc = get_sink().play_async(wav)
            aplay_started = True
        except Exception:
            log.exception("audio play_async failed; falling back to inline _speak")
            aplay_proc = None
            aplay_started = True  # don't retry on later stages

    def _aplay_finished() -> bool:
        """True iff aplay has been started AND has terminated (or never
        started in the first place because TTS was absent / wav missing)."""
        if not aplay_started:
            return False
        if aplay_proc is None:
            return True
        return aplay_proc.poll() is not None

    motion_failed = False
    stages_played = 0
    # Diary: actual sidecar SFX for the primary primitive (first matching stage).
    primary_sound_played: bool | None = None
    for stage_idx, (stage_name, stage_kind) in enumerate(sequence):
        stage_prim = registry.get(stage_name)
        stage_duration = stage_prim.duration_s if stage_prim else 2.0

        # Write 2/3 (per stage in multi-stage): primitive is about to start.
        _safe_write(
            motor_state.write_primitive_start,
            name=stage_name,
            kind=stage_kind,
            duration_s=stage_duration,
            queue_depth=queue_depth,
            path=motor_state_path,
        )
        try:
            move = build_move(stage_name, stage_kind)
            # Issue #77 — scale around rest by intensity; antennas 0 for
            # ambient / micro-expression (dance wiggle only for explicit
            # gestures). Then issue #54 re-bases torso yaw on the live pose.
            try:
                from ..motion.playback import prepare_move, rest_from_reachy
                from ..motion.scale import antenna_scale_for
                move = prepare_move(
                    move,
                    intensity=float(getattr(desire, "intensity", 1.0) or 1.0),
                    antenna_scale=antenna_scale_for(desire),
                    rest=rest_from_reachy(reachy),
                )
            except Exception:
                log.debug("intensity wrap failed (non-fatal)", exc_info=True)
            try:
                from ..core.body_yaw import relative_to_current_yaw
                move = relative_to_current_yaw(move, reachy)
            except Exception:
                log.debug("body-yaw re-base failed (non-fatal)", exc_info=True)
            _notify_watchdog_if_attached(reachy)
            # Per-primitive animation-sound policy (Settings → Animation audio).
            # SDK defaults sound=True; we pass False when the operator muted
            # this name's sidecar (or the move has no sidecar).
            try:
                from ..expression.animation_audio import play_sound_for
                _sound = play_sound_for(stage_name)
            except Exception:
                _sound = True  # fail open: historical default
            if stage_name == primitive_name or (
                primary_sound_played is None and stage_idx == 0
            ):
                primary_sound_played = bool(_sound)
            from ..motion.playback import play_move as _play_move
            _play_move(reachy, move, sound=_sound)
        except Exception as e:
            motion_failed = True
            log.exception(
                "play_move failed for %s/%s (stage %d/%d): %s",
                stage_kind, stage_name, stage_idx + 1, len(sequence), e,
            )
            # Cancel any pending synth — no point speaking after a motion
            # failure on the first stage. If aplay already started in a
            # later stage, let it finish so the user still hears the
            # message (the body just stops moving early).
            if synth_future is not None and not synth_future.done():
                synth_future.cancel()
            # Write 3/3 (failure variant): clear current primitive so the
            # UI doesn't show a stuck name. Still bump completed_count;
            # the desire is done.
            _safe_write(
                motor_state.write_primitive_done,
                queue_depth=queue_depth,
                path=motor_state_path,
            )
            return None
        stages_played += 1
        # M66 — feed the recency store so future picks deprioritise this
        # primitive. Per played stage (not per desire) so partial sequences
        # still count, and explicit-name desires (notifications, conscious
        # tool calls) feed the same anti-repetition signal the rule-table
        # picks consume. Best-effort; never touches the motor path.
        try:
            from ..expression.recency import record_fire
            record_fire(stage_name, stage_kind)
        except Exception:
            log.debug("recency record failed (non-fatal)", exc_info=True)

        # Multi-stage path: after stage 1, kick off aplay in parallel with
        # the remaining stages. We DO want stage 1 to finish first so the
        # opener primitive has rendered before the user hears the start of
        # the sentence (otherwise the body looks "behind" the voice).
        if not single_stage:
            if synth_future is not None and wav is None:
                # Stage 1 just finished — collect the synth wav now that
                # motion has masked the synth latency.
                if synth_future.done():
                    try:
                        wav = synth_future.result(timeout=0)
                    except Exception:
                        log.exception("synth future raised")
                        wav = None
                elif stage_idx == 0:
                    # Stage 1 done but synth still cooking — wait a bounded
                    # amount so we don't start the body sequence without
                    # ever speaking. 12s matches the single-stage timeout.
                    try:
                        wav = synth_future.result(timeout=12)
                    except concurrent.futures.TimeoutError:
                        log.warning("synth wav not ready after 12s; skipping TTS")
                        wav = None
                    except Exception:
                        log.exception("synth future raised")
                        wav = None
                if wav is not None:
                    synth_elapsed = time.monotonic() - synth_started_at
                    if voice_key:
                        _latency_tracker().record(voice_key, synth_elapsed)
                    log.info(
                        "synth done voice=%s actual=%.2fs "
                        "(estimate was %.2fs, headstart=%.2fs)",
                        voice_key, synth_elapsed, expected_synth_s, headstart_s,
                    )
                _start_aplay_if_ready()

            # M20.13 sequencing rule: if aplay has already finished and we
            # still have more stages queued, STOP — don't truncate the
            # current stage (already finished), but don't start the next
            # one either. Closer "holding" past TTS is handled by the
            # final wait-for-aplay block below; this branch handles the
            # opposite case (TTS ends early).
            if aplay_started and _aplay_finished() and stage_idx + 1 < len(sequence):
                log.info(
                    "M20.13 stop: aplay finished after stage %d/%d; "
                    "skipping remaining stages",
                    stage_idx + 1, len(sequence),
                )
                break

    # ---- 5. Finalize TTS: aplay (single-stage) OR wait for parallel aplay. ----
    if single_stage:
        # Pre-M20.13 path — preserves historical semantics for non-notification
        # desires and for content desires when REACHY_NOTIFY_ANIM_OFF=1.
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
            if voice_key and wav is not None:
                # Only fold a REAL synth latency into the EMA. On timeout/error
                # synth_elapsed is the ~12s deadline, not an actual latency, and
                # would inflate the headstart estimate for subsequent desires
                # (spurious pre-wake delays). The multi-stage path guards this
                # the same way.
                _latency_tracker().record(voice_key, synth_elapsed)
            log.info(
                "synth done voice=%s actual=%.2fs (estimate was %.2fs, headstart=%.2fs)",
                voice_key, synth_elapsed, expected_synth_s, headstart_s,
            )
            if wav is not None and Path(wav).exists():
                try:
                    from ..tts.audio_sink import get_sink
                    get_sink().play_blocking(wav)
                except Exception:
                    log.exception("audio play_blocking failed")
            elif announce_text:
                log.warning(
                    "no wav produced for desire %s; falling back to inline speak",
                    desire.id,
                )
                _speak(announce_text,
                       engine=desire.announce_engine,
                       voice=desire.announce_voice,
                       instructions=_instructions_for(desire))
    else:
        # Multi-stage path — the closer (last played stage) "holds" by
        # waiting for the parallel aplay to drain. Bounded so a stuck
        # aplay process can't pin the executor indefinitely.
        if aplay_proc is not None:
            try:
                aplay_proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                log.warning("aplay still running after 60s; killing")
                try:
                    aplay_proc.kill()
                    aplay_proc.wait(timeout=2)
                except Exception:
                    log.debug("aplay kill cleanup failed (non-fatal)", exc_info=True)
            except Exception:
                log.exception("aplay wait raised")
        elif synth_future is not None and not aplay_started and announce_text:
            # Multi-stage but we never managed to spawn aplay (wav missing
            # or Popen failed). Fall back to inline _speak so the user
            # still hears the message — degraded but not silent.
            log.warning(
                "no wav produced for desire %s (multi-stage); falling back to inline speak",
                desire.id,
            )
            _speak(announce_text,
                   engine=desire.announce_engine,
                   voice=desire.announce_voice,
                   instructions=_instructions_for(desire))

    # Write 3/3 (success): clear current primitive + bump counter.
    _safe_write(
        motor_state.write_primitive_done,
        queue_depth=queue_depth,
        path=motor_state_path,
    )
    log.info("desire %s done (played %d/%d stage%s)",
             desire.id, stages_played, len(sequence),
             "s" if len(sequence) != 1 else "")
    # Activity diary: record the played primitive(s) + head end-state so the
    # operator can curate which expressions leave the head level vs facing down.
    # Best-effort; never raises into the motor path.
    try:
        from ..behaviours.activity_diary import log_activity
        log_activity(
            primitive=primitive_name,
            kind=kind,
            mode="subconscious",
            source=getattr(desire, "source", None),
            intent=getattr(desire, "intent", None),
            intensity=getattr(desire, "intensity", None),
            duration_s=duration,
            primitives=[s[0] for s in sequence],
            sound_played=primary_sound_played,
        )
    except Exception:
        log.debug("activity diary log failed (non-fatal)", exc_info=True)
    return plan


def _notify_watchdog_if_attached(reachy: ReachyLike) -> None:
    """If the service attached a watchdog to `reachy`, ping it just before play_move."""
    wd = getattr(reachy, "_subconscious_watchdog", None)
    if wd is not None:
        try:
            wd.note_play_move_commanded()
        except Exception:
            log.debug("watchdog ping failed (non-fatal)", exc_info=True)


def _speak(text: str, *, engine: str | None = None, voice: str | None = None,
           instructions: str | None = None) -> None:
    """Speak via the configured TTS engine (M22). Best-effort; never raises.
    Also updates the last_announce marker so the top navbar (and WS clients)
    see the activity message in realtime."""
    try:
        from ..tts import speak
        speak(text, engine=engine, voice=voice, instructions=instructions)
    except Exception:
        log.exception("TTS failed (text=%r)", text[:50])
    # Update marker for UI activity feed (mode changes, animations, greets, etc.)
    try:
        from ..core.announce_marker import write_announce_marker
        write_announce_marker(text)
    except Exception:
        pass  # never break playback for the marker
