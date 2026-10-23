"""Structural STT / TTS filters (issue #155).

Drop noise-only and filler transcripts before a turn starts. Never send a
punctuation-only or emoji-only chunk to TTS. This is a shape check on the
string — not phrase matching of mode semantics.
"""

from __future__ import annotations

import re

from .remote_stt import strip_moss_tags

# One or more ``[tag]`` groups and optional space — MOSS / Whisper non-speech.
_BRACKET_TAGS = re.compile(r"^(?:\s*\[[^\[\]]+\]\s*)+$")
_FILLER_TOKENS = frozenset({
    "okay", "ok", "oh", "ah", "uh", "um", "hmm", "mm", "mhm", "huh",
    "yeah", "yep", "wow",
    "嗯", "啊", "哦", "呃", "唔",
})
# Keep letters and numbers; drop punctuation so "Okay." → "okay".
_TOKEN_KEEP = re.compile(r"[^\w]+", re.UNICODE)


def is_noise_or_filler_transcript(text: str) -> bool:
    """True when ``text`` should not start a turn or barge-in.

    Speaker tags are stripped first so ``[S01] Okay.`` is still filler
    and ``[S01] [sniff]`` is still noise (issue #156).
    """
    t = strip_moss_tags(text or "")
    if not t:
        return True
    if _BRACKET_TAGS.match(t):
        return True
    if not any(ch.isalnum() for ch in t):
        return True
    tokens = [p for p in _TOKEN_KEEP.sub(" ", t).strip().lower().split() if p]
    if not tokens:
        return True
    # Sound tags and lone / all-filler tokens (including CJK filler
    # syllables). Real short replies ("yes", "no", "stop", "thank you")
    # must still start a turn (issue #162).
    return all(tok in _FILLER_TOKENS for tok in tokens)


def is_speakable_tts_text(text: str) -> bool:
    """False for empty, punctuation-only, or emoji-only TTS chunks."""
    t = (text or "").strip()
    if not t:
        return False
    return any(ch.isalnum() for ch in t)
