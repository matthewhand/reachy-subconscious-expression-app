"""Reply-level off-task guard (before speech). Not a TTS sanitizer."""
from __future__ import annotations

NEUTRAL_LINE = "I'm here."
OFF_TASK_RETRY_NOTE = (
    "Your last reply was not a spoken answer for this robot. "
    "Reply in one short spoken sentence. No JSON, no tool payloads, "
    "and do not claim you lack a body."
)


def is_off_task_reply(text: str) -> bool:
    return False
