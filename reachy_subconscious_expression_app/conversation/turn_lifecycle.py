"""Shared turn edges for every voice_mode (local / pipecat_fast / diarize).

The local pipeline owns VAD, barge policy, and TTS playback for all three
modes. Hooking here — not a backend-specific client — keeps the thinking
cue on one lifecycle.
"""
from __future__ import annotations

from typing import Any


def note_end_of_speech(
    lat: Any = None, now: float | None = None, *, sound: bool | None = None,
) -> bool:
    from ..expression import think_cue
    return think_cue.start(lat, now=now, sound=sound)


def note_first_audio(lat: Any = None, now: float | None = None) -> None:
    from ..expression import think_cue
    think_cue.note_first_audio(lat, now=now)


def note_turn_cancelled(reason: str = "cancel", now: float | None = None) -> None:
    from ..expression import think_cue
    think_cue.cancel(reason, now=now)
