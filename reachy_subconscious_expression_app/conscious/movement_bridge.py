"""MovementManager-shaped bridge: conv expression -> desires queue (M62).

The stock conversation app builds a ``MovementManager`` that owns the robot
and commands motors directly (head wobble, queued emotion/dance moves, head
gotos, head-tracking). Running that alongside our in-process subconscious —
the other motor owner — is exactly the dual-owner conflict that nearly
toppled the robot and forced the systemd containment.

When we fold the conv loop in-process (M62) we hand it THIS object in place of
the real ``MovementManager``. It commands no motors. The expressive calls
(``queue_move`` for emotions/dances) are translated into ``MotionDesire``s and
pushed onto the shared desires queue, so the subconscious — the single motor
owner (M1.7) — performs the gesture in its own primitive vocabulary. The
remaining methods the conv app calls (listening hints, precise head gotos,
speech offsets, lifecycle) are safe no-ops: motion is owned by the
subconscious, so the conv side only needs to *signal* intent, not move.

Surface mirrors exactly the eight ``movement_manager.<attr>`` references in
the conversation app (verified by grep): ``clear_move_queue``, ``is_idle``,
``queue_move``, ``set_listening``, ``set_moving_state``, ``set_speech_offsets``,
``start``, ``stop``.
"""

from __future__ import annotations

import logging

from ..core.queue import DesiresQueue
from ..core.schema import Intent, MotionDesire, Prosody
from ..core.tool_helpers import build_desire
from .conv_activity import mark_conversation_activity

log = logging.getLogger("conscious.bridge")


# Keyword -> (intent, prosody). The conv emotion/dance libraries are HF-hosted
# and their exact names vary by version, so we map on lowercased-substring
# match rather than an exhaustive name table — robust to library churn and to
# names we have not seen. First match wins; order matters (more specific
# emotional reads before broad ones). Unmatched names fall through to the
# default below. Every (intent, prosody) here is a value in schema.Intent /
# schema.Prosody — keep them in sync if those enums change.
_KEYWORD_MAP: list[tuple[tuple[str, ...], Intent, Prosody]] = [
    (("greet", "hello", "hi", "wave", "welcome"), "greet", "warm"),
    (("happy", "joy", "laugh", "amus", "excit", "cheer", "smile", "fun"),
     "amused", "energetic"),
    (("curious", "question", "interest", "wonder", "think", "ponder"),
     "curious", "calm"),
    (("alert", "surprise", "shock", "scared", "fear", "afraid", "startl"),
     "alert", "serious"),
    (("angry", "frustrat", "annoy", "mad", "upset"), "alert", "serious"),
    (("yes", "nod", "agree", "approve", "ack"), "acknowledge", "warm"),
    (("no", "shake", "disagree", "decline", "refuse", "reject"),
     "decline", "serious"),
    (("sad", "disappoint", "cry", "down", "gloom", "calm", "rest", "sleep"),
     "calm", "serious"),
    (("dance", "groove", "party", "wiggle", "boogie", "spin"),
     "amused", "energetic"),
]

# When nothing matches: a gentle acknowledge. Picked over a strong emotion so
# an unrecognised conv gesture reads as "I registered that", not a random
# theatrical move.
_DEFAULT_INTENT: Intent = "acknowledge"
_DEFAULT_PROSODY: Prosody = "calm"


def _name_to_intent(name: str) -> tuple[Intent, Prosody]:
    """Map a conv emotion/dance name to one of our (intent, prosody) buckets."""
    low = (name or "").lower()
    for keywords, intent, prosody in _KEYWORD_MAP:
        if any(k in low for k in keywords):
            return intent, prosody
    return _DEFAULT_INTENT, _DEFAULT_PROSODY


def _move_name(move: object) -> str | None:
    """Extract the gesture name from a conv queue-move object.

    ``EmotionQueueMove`` exposes ``.emotion_name``; ``DanceQueueMove`` exposes
    ``.move_name``; ``GotoQueueMove`` (a precise interpolated head pose) has
    neither — we cannot reproduce an arbitrary pose motor-free, so those are
    intentionally dropped (return None) and the subconscious keeps its own pose.
    """
    for attr in ("emotion_name", "move_name"):
        val = getattr(move, attr, None)
        if isinstance(val, str) and val:
            return val
    return None


class ConvMovementBridge:
    """Drop-in for the conv app's MovementManager that commands no motors.

    Construct with the shared desires queue; expressive calls become desires.
    Thread-safe to the extent the queue is (file-locked enqueue).
    """

    def __init__(self, queue: DesiresQueue | None = None) -> None:
        self.queue = queue or DesiresQueue()
        # Diagnostics: how many gestures we bridged vs. dropped.
        self.bridged = 0
        self.dropped = 0

    # ---- the expressive call we actually bridge --------------------------

    def queue_move(self, move: object) -> None:
        """Translate a conv emotion/dance move into a desire on our queue."""
        # A robot gesture is a live-conversation touchpoint — stamp it so the
        # motor owner won't auto-sleep mid-chat (see conv_activity).
        mark_conversation_activity()
        name = _move_name(move)
        if name is None:
            # A precise head goto (or an unknown move shape): nothing to bridge.
            self.dropped += 1
            log.debug("queue_move: no name on %s — dropped (motor-free)",
                      type(move).__name__)
            return
        intent, prosody = _name_to_intent(name)
        try:
            desire = build_desire(
                source="tool_call",
                intent=intent,
                prosody=prosody,
                # Conv gestures are deliberate expressions — give them a bit
                # more presence than the ambient default.
                intensity=0.6,
            )
            self.queue.enqueue(desire)
            self.bridged += 1
            log.info("bridged conv gesture %r -> intent=%s prosody=%s",
                     name, intent, prosody)
        except Exception:
            self.dropped += 1
            log.exception("failed to bridge conv gesture %r", name)

    # ---- no-ops: motion is owned by the subconscious ---------------------

    def set_listening(self, listening: bool) -> None:
        """Conv listening hint, fired on the realtime backend's user-speech VAD
        edges (``speech_started`` / ``speech_stopped``). The subconscious runs
        its own antenna-listening idle animation (M69), so we don't mirror the
        motion — but a VAD edge is the clearest "a human is talking to me right
        now" signal we get, so we stamp it as a conversation touchpoint so the
        motor owner won't auto-sleep mid-chat (see conv_activity)."""
        mark_conversation_activity()

    def set_moving_state(self, duration_s: float) -> None:
        """Conv marks itself mid-move for ``duration_s``. We don't move, so
        there is nothing to mark — no-op."""

    def set_speech_offsets(self, *args: object, **kwargs: object) -> None:
        """Head-wobble speech offset sink (normally fed by HeadWobbler, which
        we disable by passing ``head_wobbler=None``). No-op."""

    def clear_move_queue(self) -> None:
        """Conv asks to flush ITS move queue. We deliberately do NOT clear the
        shared desires queue here — that would wipe the subconscious's own
        ambient/notification desires. No-op."""

    def is_idle(self) -> bool:
        """The conv app gates its 15 s idle-nudge on this. We hold no moves, so
        we are always idle — report True so the conv keeps its idle behaviour."""
        return True

    def start(self) -> None:
        """Lifecycle no-op — there is no motor loop to start here."""
        log.info("ConvMovementBridge start (motor-free; gestures -> desires)")

    def stop(self) -> None:
        """Lifecycle no-op."""
        log.info("ConvMovementBridge stop (bridged=%d dropped=%d)",
                 self.bridged, self.dropped)
