"""Motion executor — turns MotionDesires into actual SDK play_move calls.

For M6 v1 this is synchronous: drain the queue, for each desire resolve
a concrete primitive name (via explicit `primitives` or the registry's
pick_for_intent), build the SDK Move object, and play it. Preemption
(the `interruptible` flag) is deferred to M9+.
"""

from __future__ import annotations

import logging
from typing import Protocol

from ..primitives import PrimitiveKind, PrimitiveRegistry
from ..schema import MotionDesire, MotionPlan, desire_to_plan

log = logging.getLogger("motion_exec")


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


def execute_desire(
    desire: MotionDesire,
    reachy: ReachyLike,
    registry: PrimitiveRegistry,
) -> MotionPlan | None:
    """Resolve + play. Returns the MotionPlan that was executed, or None if skipped.

    A None return means the desire was logged + dropped (no primitive matched,
    or intensity 0.0, or whatever the policy decides). The caller should not
    re-enqueue.
    """
    if desire.intensity == 0.0 and desire.intent == "calm":
        # Special-case: the sleep tool emits a calm/0.0 sentinel. M8 handles it.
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

    log.info("executing desire %s -> %s/%s intensity=%.2f duration~%.1fs%s",
             desire.id, kind, primitive_name, plan.intensity, plan.duration_s,
             " (+TTS)" if desire.announce_text else "")
    try:
        move = build_move(primitive_name, kind)
        reachy.play_move(move)
    except Exception as e:
        log.exception("play_move failed for %s/%s: %s", kind, primitive_name, e)
        return None

    # Optional announcement after motion (M1.7 broker pattern — subconscious
    # is the single motor-owner, so TTS also lives here to share the same
    # `with motor_lock` window). espeak today; piper in M22.
    if desire.announce_text:
        _speak(desire.announce_text)

    log.info("desire %s done", desire.id)
    return plan


def _speak(text: str) -> None:
    """Speak via espeak → plug:reachymini_audio_sink. Best-effort; never raises."""
    import subprocess
    import tempfile
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as t:
        wav = t.name
    try:
        synth = subprocess.run(
            ["espeak", "-s", "160", "-w", wav, text],
            capture_output=True, text=True, timeout=10,
        )
        if synth.returncode != 0:
            log.warning("espeak synth rc=%d: %s", synth.returncode, synth.stderr[:200])
            return
        play = subprocess.run(
            ["aplay", "-q", "-D", "plug:reachymini_audio_sink", wav],
            capture_output=True, text=True, timeout=30,
        )
        if play.returncode != 0:
            log.warning("aplay rc=%d: %s", play.returncode, play.stderr[:200])
    except Exception:
        log.exception("TTS failed (text=%r)", text[:50])
