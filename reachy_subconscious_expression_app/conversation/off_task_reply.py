"""Reply-level off-task guard (before speech). Not a TTS sanitizer.

PR #182 strips leftover JSON at the TTS choke. This module decides
whether a finished model reply is speakable at all: standalone JSON,
memory-dedup payload shapes, or clearly off-task boilerplate. User
intent is not keyword-matched here.
"""
from __future__ import annotations

import json
import re

NEUTRAL_LINE = "I'm here."
OFF_TASK_RETRY_NOTE = (
    "Your last reply was not a spoken answer for this robot. "
    "Reply in one short spoken sentence. No JSON, no tool payloads, "
    "and do not claim you lack a body."
)

_DEDUP_KEYS = frozenset({"is_duplicate", "uuid", "summary"})
_STAGE_ONLY = re.compile(r"^\*[^*]+\*$")
# Whole-word only — "wait" / "again" / "said" must not match.
_WORD_AI = re.compile(r"\b(ai|assistant)\b", re.IGNORECASE)
# Specific embodiment-denial phrases (assistant reply, not user intent).
_DENY_BODY = re.compile(
    r"("
    r"just an ai( assistant)?"
    r"|language model"
    r"|(without|don't have|do not have).{0,40}"
    r"(a )?(physical )?(robot )?body"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_DENY_ACT = re.compile(
    r"(can't|cannot|unable).{0,24}literally (power down|sleep|rest)",
    re.IGNORECASE,
)


def _try_json_value(text: str):
    s = (text or "").strip()
    if not s:
        return None
    try:
        return json.loads(s)
    except Exception:
        try:
            val, end = json.JSONDecoder().raw_decode(s)
        except Exception:
            return None
        if s[end:].strip():
            return None
        return val


def is_standalone_json(text: str) -> bool:
    s = (text or "").strip()
    if not s or s[0] not in "{[":
        return False
    return isinstance(_try_json_value(s), (dict, list))


def _iter_json_objects(text: str):
    s = text or ""
    idx = s.find("{")
    while idx >= 0:
        try:
            val, end = json.JSONDecoder().raw_decode(s[idx:])
        except Exception:
            idx = s.find("{", idx + 1)
            continue
        if isinstance(val, dict):
            yield val
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    yield item
        idx = s.find("{", idx + max(end, 1))


def contains_dedup_payload(text: str) -> bool:
    for obj in _iter_json_objects(text):
        if _DEDUP_KEYS <= set(obj):
            return True
    return False


def should_hold_speech(text: str) -> bool:
    """Hold TTS for a first sentence that looks like JSON or off-task.

    Ordinary prose is released as soon as the chunker emits it, so first
    audio still starts at the first sentence (not after the full reply).
    """
    s = (text or "").strip()
    if not s:
        return False
    if s[0] in "{[":
        return True
    return is_off_task_reply(s)


def is_off_task_reply(text: str) -> bool:
    """True when *text* must not be spoken as a turn reply."""
    s = (text or "").strip()
    if not s:
        return False
    if is_standalone_json(s):
        return True
    if contains_dedup_payload(s):
        return True
    if _STAGE_ONLY.match(s):
        return True
    if _DENY_BODY.search(s) and _WORD_AI.search(s):
        return True
    if _DENY_ACT.search(s) and _WORD_AI.search(s):
        return True
    return False
