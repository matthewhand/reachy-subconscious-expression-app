"""Conversation-activity heartbeat (M62).

A tiny shared signal so the single motor owner (the subconscious) can tell
whether a conversation is *live right now* and refuse to auto-sleep the motors
mid-chat. The stock 15 s motor nap only re-anchors on executed desires, so when
the user is mid-sentence and the robot is simply *listening* (no gesture for
15 s) the nap fires — the robot announces "Going to rest" and disengages in the
middle of a conversation. That is the bug this closes.

Touchpoints are stamped by :class:`ConvMovementBridge` — the object the conv
loop calls as its ``MovementManager`` — at the moments that only happen during
a real exchange:

* ``set_listening(True/False)`` — the realtime backend's user-speech VAD edges
  (``openai_realtime.py`` calls it on ``input_audio_buffer.speech_started`` /
  ``speech_stopped``); and
* ``queue_move`` — a robot gesture/emotion the conv chose to play.

The subconscious reads the freshness (``conversation_activity_age_s``) and, while
it is within a grace window, treats the conversation as activity and defers the
nap. A notification-only idle (no conversation touchpoints) still naps promptly.

Why a file rather than an in-memory flag: the conv loop and the motor loop are
separate threads in the folded app and separate *processes* in standalone mode.
An mtime stamp is the same lock-free, cross-context seam the guardian's activity
file already uses, so the signal works identically in both deployments and is
trivially observable (``stat``) for debugging.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from ..core.ephemeral_paths import path_for

log = logging.getLogger("conscious.conv_activity")

# Import-time resolve (env at import wins); tests monkeypatch this attribute.
CONV_ACTIVITY_FILE = path_for("conv_activity")

# Callers mark on every 20 ms speech/reply frame from the conv asyncio loop.
# Consumers use grace windows of 15 s and more, so one disk stamp per 0.5 s is
# plenty, and a file write per frame starves the loop (it also has to answer
# WebRTC consent checks, or the Pipecat server drops the call).
MIN_STAMP_INTERVAL_S = 0.5
_last_stamp: tuple[object, float] | None = None   # (file, monotonic time)


def mark_conversation_activity() -> None:
    """Best-effort: stamp "a conversation touchpoint happened now".

    Never raises — a transient FS hiccup must not crash the conv loop. A missed
    stamp only risks an earlier-than-ideal nap, which the next touchpoint undoes.
    """
    global _last_stamp
    now = time.monotonic()
    last = _last_stamp
    if (last is not None and last[0] is CONV_ACTIVITY_FILE
            and now - last[1] < MIN_STAMP_INTERVAL_S):
        return
    try:
        CONV_ACTIVITY_FILE.write_text(f"{time.time():.3f}\n")
        _last_stamp = (CONV_ACTIVITY_FILE, now)
    except Exception:
        log.debug("mark_conversation_activity failed", exc_info=True)


def conversation_activity_age_s() -> float:
    """Seconds since the last conversation touchpoint.

    Returns ``+inf`` when no conversation has ever stamped (file missing) or the
    stamp is unreadable, so a missing/garbled signal reads as "no conversation"
    and can never pin the robot awake.
    """
    try:
        return max(0.0, time.time() - CONV_ACTIVITY_FILE.stat().st_mtime)
    except FileNotFoundError:
        return float("inf")
    except Exception:
        log.debug("conversation_activity_age_s failed", exc_info=True)
        return float("inf")


def clear_conversation_activity() -> None:
    """Drop the conversation heartbeat so "conv live" consumers release.

    Used when entering guard mode (or other non-chat postures) so a stale
    touchpoint cannot keep wake-word disarmed / motor-nap deferred after
    ``conscious.stop()``. Best-effort; never raises.
    """
    global _last_stamp
    _last_stamp = None
    try:
        CONV_ACTIVITY_FILE.unlink(missing_ok=True)
    except Exception:
        log.debug("clear_conversation_activity failed", exc_info=True)
