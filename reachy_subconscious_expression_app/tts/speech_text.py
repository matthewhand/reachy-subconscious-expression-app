"""Strip markdown / markup from text before any TTS backend hears it.

One pure choke: :func:`prepare_speech_text` / :func:`sanitize_speech_text`.
Every spoken reply — announcement engines, ``speak()``, conversation HTTP
(F5 / hub), onboard espeak, and sentence-chunked streaming — must pass
through this module so TTS never reads asterisks or hashes aloud.

Emoji are removed from the spoken string and published on a side channel
(:func:`last_stripped_emoji` / :func:`take_stripped_emoji`) so the
expression system can consume them later. This module never imports the
motion executor or mood writer.
"""

from __future__ import annotations

import json
import re
import threading
from dataclasses import dataclass

# Keep this short: it is spliced into voice system prompts (latency).
SPEECH_STYLE_LINE = (
    "Reply in plain spoken sentences. "
    "No markdown, lists, emoji, or code formatting."
)

_UNICODE_SPACE = re.compile(r"[\u00a0\u1680\u2000-\u200a\u202f\u205f\u3000]")
_STRIP_INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff\u00ad]")
_CTRL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_SPACE = re.compile(r"[ \t]+")
_HYPHEN_TRANSLATE = str.maketrans({
    "\u2010": "-", "\u2011": "-", "\u2012": "-",
    "\u2013": "-", "\u2014": "-", "\u2212": "-", "\u2043": "-",
})

# One grapheme-ish emoji: flags, keycaps, ZWJ sequences, skin tones.
_EMOJI_ONE = re.compile(
    r"(?:"
    r"[\U0001F1E6-\U0001F1FF]{2}"
    r"|[0-9#*]\uFE0F?\u20E3"
    r"|(?:[\U0001F300-\U0001FAFF]|[\u2600-\u27BF])"
    r"(?:[\U0001F3FB-\U0001F3FF])?"
    r"(?:\uFE0F)?"
    r"(?:\u200d(?:[\U0001F300-\U0001FAFF]|[\u2600-\u27BF])"
    r"(?:[\U0001F3FB-\U0001F3FF])?(?:\uFE0F)?)*"
    r")"
)

_INCOMPLETE_SUFFIX = re.compile(
    r"("
    r"\[[^\]]*$"
    r"|\[[^\]]+\]\([^)]*$"
    r"|https?://\S*$"
    r"|www\.\S*$"
    r"|<[^>]*$"
    r"|:[a-zA-Z0-9_+-]{0,32}$"
    r"|(?<=\d)[*×]$"
    r"|(?<!`)`(?!`)[^`]*$"
    r"|[ \t]*[*_~#|>]+$"
    r")$",
    re.IGNORECASE,
)

_lock = threading.Lock()
_last_emoji: tuple[str, ...] = ()


@dataclass(frozen=True)
class SpeechSanitizeResult:
    """Spoken text plus emoji removed from it, in encounter order."""

    text: str
    emoji: tuple[str, ...]


def reset_stripped_emoji() -> None:
    """Test helper: clear the expression side channel."""
    global _last_emoji
    with _lock:
        _last_emoji = ()


def last_stripped_emoji() -> tuple[str, ...]:
    """Emoji removed by the latest sanitize, in order (peek).

    Side channel for a future expression consumer. Not wired to motion.
    """
    with _lock:
        return _last_emoji


def take_stripped_emoji() -> tuple[str, ...]:
    """One-shot consume of :func:`last_stripped_emoji`."""
    global _last_emoji
    with _lock:
        out = _last_emoji
        _last_emoji = ()
        return out


def _publish(emoji: tuple[str, ...]) -> None:
    global _last_emoji
    with _lock:
        _last_emoji = emoji


def _count_nonoverlap(s: str, tok: str) -> int:
    """Count non-overlapping ``tok`` so ``***`` is not three ``**`` hits."""
    n = 0
    i = 0
    step = len(tok)
    if step == 0:
        return 0
    while True:
        j = s.find(tok, i)
        if j < 0:
            return n
        n += 1
        i = j + step


def _unicode_cleanup(text: str) -> str:
    t = _UNICODE_SPACE.sub(" ", text or "")
    t = _STRIP_INVISIBLE.sub("", t)
    t = _CTRL.sub("", t)
    t = t.replace("\u2026", "...")
    return t.translate(_HYPHEN_TRANSLATE)


def _extract_emoji(text: str) -> tuple[str, ...]:
    if not text:
        return ()
    return tuple(_EMOJI_ONE.findall(text))


def looks_like_json_blob(text: str) -> bool:
    """True when ``text`` is a standalone JSON object or array.

    Memory / de-dup tool results (``is_duplicate``, ``uuid``, ``summary``)
    arrive this way. They must never be spoken.
    """
    s = (text or "").strip()
    if not s or s[0] not in "{[":
        return False
    try:
        val = json.loads(s)
    except Exception:
        decoder = json.JSONDecoder()
        try:
            val, end = decoder.raw_decode(s)
        except Exception:
            return False
        if end < len(s) and s[end:].strip():
            return False
    return isinstance(val, (dict, list))


def _drop_standalone_json(text: str) -> str:
    """Remove complete JSON objects/arrays that stand alone or at edges.

    A ``{`` / ``[`` that does not decode is kept as one run so a later
    valid object inside the leftover is still seen, and the run is not
    nibbled character by character.
    """
    if not text:
        return text
    decoder = json.JSONDecoder()
    i = 0
    parts: list[str] = []
    n = len(text)
    while i < n:
        if text[i] in "{[":
            try:
                val, end = decoder.raw_decode(text, i)
            except Exception:
                j = i + 1
                while j < n and text[j] not in "{[":
                    j += 1
                parts.append(text[i:j])
                i = j
                continue
            if isinstance(val, (dict, list)):
                prev = text[:i].rstrip()
                if not prev or prev[-1] in ".!?:;,\n":
                    i = end
                    continue
            parts.append(text[i:end])
            i = end
            continue
        parts.append(text[i])
        i += 1
    return "".join(parts)


def _looks_like_action_phrase(inner: str) -> bool:
    """Stage-direction-ish: multi-word, or a short verb-like token."""
    words = [w for w in (inner or "").split() if w]
    if not words:
        return False
    if len(words) >= 2:
        return True
    first = re.sub(r"[^A-Za-z]", "", words[0]).lower()
    if not first:
        return False
    return first.endswith(("ing", "ed")) or (
        first.endswith("s") and not first.endswith("ss") and len(first) > 2
    )


_STAGE_DIR = re.compile(r"(?<!\*)\*(?!\*)([^*\n]+?)(?<!\*)\*(?!\*)")


def _drop_stage_directions_once(text: str) -> str:
    """One LTR pass: edge checks use the already-cleaned prefix."""
    out: list[str] = []
    last = 0
    for m in _STAGE_DIR.finditer(text):
        out.append(text[last:m.start()])
        inner = m.group(1).strip()
        before = "".join(out).rstrip()
        after = text[m.end():].lstrip()
        standalone = not before and not after
        before_edge = not before or before[-1] in ".!?:;\n"
        after_edge = not after or after[0] in ".!?"
        words = [w for w in inner.split() if w]
        action = _looks_like_action_phrase(inner)
        # Multi-word action phrases are stage directions even mid-clause
        # (`Sure *adjusts sunglasses* *waves*`). Single-word verbs drop
        # only at sentence edges so *really* / *very* stay as emphasis.
        if standalone or (action and (len(words) >= 2 or before_edge or after_edge)):
            out.append(" ")
        else:
            out.append(inner)
        last = m.end()
    out.append(text[last:])
    return "".join(out)


def _drop_stage_directions(text: str) -> str:
    """Drop roleplay ``*adjusts sunglasses*`` spans; keep in-sentence emphasis.

    Repeat so dropping a trailing ``*waves*`` exposes the previous action
    as a sentence-edge span.
    """
    prev = None
    cur = text
    for _ in range(8):
        if cur == prev:
            break
        prev = cur
        cur = _drop_stage_directions_once(cur)
    return cur


def _strip_markdown(text: str) -> str:
    t = text
    t = re.sub(r"```[\w+-]*\r?\n[\s\S]*?```", " ", t)
    t = re.sub(r"~~~[\w+-]*\r?\n[\s\S]*?~~~", " ", t)
    t = re.sub(r"(?m)^\s*(```[\w+-]*|~~~)\s*$", " ", t)
    t = re.sub(r"</?[^>]+>", " ", t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"<https?://[^>]+>", " link ", t, flags=re.IGNORECASE)
    t = re.sub(r"https?://[^\s<>\]]+|www\.[^\s<>\]]+", " link ", t, flags=re.IGNORECASE)
    t = re.sub(r"(?m)^\s{0,3}(?:[-*_]){3,}\s*$", " ", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", t)
    t = re.sub(r"(?m)^\s{0,3}>\s?", "", t)
    t = re.sub(r"(?m)^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$", " ", t)
    t = re.sub(r"(?m)^\s{0,3}[-*+]\s+", "", t)
    t = re.sub(r"(?m)^\s{0,3}\d+[.)]\s+", "", t)
    t = re.sub(r"\s*\|\s*", ", ", t)
    t = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", t)
    t = re.sub(r"___(.+?)___", r"\1", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    t = re.sub(r"~~(.+?)~~", r"\1", t)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = _drop_stage_directions(t)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*]+?)(?<!\s)\*(?![\w*])", r"\1", t)
    t = re.sub(r"(?<![\w_])_(?!\s)([^_]+?)(?<!\s)_(?![\w_])", r"\1", t)
    t = re.sub(r"(?<!\w)\*{1,3}(?=\w)", "", t)
    t = re.sub(r"(?<=\w)\*{1,3}(?!\w)", "", t)
    t = re.sub(r"(?<!\w)_{1,3}(?=\w)", "", t)
    t = re.sub(r"(?<=\w)_{1,3}(?!\w)", "", t)
    t = re.sub(r":[a-zA-Z0-9_+-]+:", " ", t)
    t = re.sub(r"(\d)\s*[*×]\s*(\d)", r"\1 times \2", t)
    t = re.sub(r"(?<!\w)[*_~`#|]+(?!\w)", " ", t)
    t = re.sub(r"(?m)^\s*#+\s*", "", t)
    return t


def _collapse_ws(text: str, *, trim: bool = True) -> str:
    t = re.sub(r"\n{2,}", " ", text)
    t = re.sub(r"\n", ", ", t)
    t = _MULTI_SPACE.sub(" ", t)
    t = re.sub(r"(?:,\s*){2,}", ", ", t)
    if trim:
        return t.strip(" \t,")
    return t


def _sanitize_body(text: str, *, trim: bool = True) -> SpeechSanitizeResult:
    raw = text or ""
    emoji = _extract_emoji(raw)
    t = _EMOJI_ONE.sub(" ", raw)
    t = _unicode_cleanup(t)
    t = _strip_markdown(t)
    t = _drop_standalone_json(t)
    t = _collapse_ws(t, trim=trim)
    return SpeechSanitizeResult(text=t, emoji=emoji)


def sanitize_speech_text(
    text: str, *, publish: bool = True,
) -> SpeechSanitizeResult:
    """Sanitize a complete utterance. Updates the emoji side channel."""
    result = _sanitize_body(text, trim=True)
    if publish:
        _publish(result.emoji)
    return result


def prepare_speech_text(text: str, *, publish: bool = True) -> str:
    """Choke-point helper: spoken text only (side channel still updated)."""
    return sanitize_speech_text(text, publish=publish).text


def _split_incomplete(buf: str) -> tuple[str, str]:
    """Hold a suffix that may be an unfinished markdown construct."""
    if not buf:
        return "", ""
    if _count_nonoverlap(buf, "```") % 2 == 1:
        idx = buf.rfind("```")
        return buf[:idx], buf[idx:]
    if buf.count("{") > buf.count("}"):
        # Hold from the first unclosed brace so nested JSON is not emitted.
        idx = buf.find("{")
        if idx == 0 or buf[idx - 1].isspace() or buf[idx - 1] in ".!?:":
            return buf[:idx], buf[idx:]
    if buf.count("[") > buf.count("]"):
        idx = buf.find("[")
        if idx == 0 or buf[idx - 1].isspace() or buf[idx - 1] in ".!?:":
            return buf[:idx], buf[idx:]
    # *** before ** so a closer like **text*** is not split on the last **.
    for tok in ("***", "___", "**", "__"):
        if _count_nonoverlap(buf, tok) % 2 == 1:
            idx = buf.rfind(tok)
            return buf[:idx], buf[idx:]
    m = _INCOMPLETE_SUFFIX.search(buf)
    if m:
        return buf[:m.start()], buf[m.start():]
    return buf, ""


class SpeechTextSanitizer:
    """Incremental sanitizer for sentence-chunked streaming TTS."""

    def __init__(self) -> None:
        self._carry = ""
        self._emoji: list[str] = []

    @property
    def emoji(self) -> tuple[str, ...]:
        return tuple(self._emoji)

    def feed(self, chunk: str) -> SpeechSanitizeResult:
        buf = self._carry + (chunk or "")
        safe, self._carry = _split_incomplete(buf)
        if safe == "":
            return SpeechSanitizeResult(text="", emoji=())
        # Streaming tokens often start with a space (" there"). Do not trim
        # edges here; prepare_speech_text trims a finished utterance.
        result = _sanitize_body(safe, trim=False)
        self._emoji.extend(result.emoji)
        if self._emoji:
            _publish(tuple(self._emoji))
        return SpeechSanitizeResult(text=result.text, emoji=result.emoji)

    def flush(self) -> SpeechSanitizeResult:
        leftover = self._carry
        self._carry = ""
        if leftover == "":
            return SpeechSanitizeResult(text="", emoji=())
        result = _sanitize_body(leftover, trim=False)
        self._emoji.extend(result.emoji)
        if self._emoji:
            _publish(tuple(self._emoji))
        # Marker-only leftover (`**`, ```) becomes spaces; do not append
        # padding after the last real word. Keep a leftover that still
        # has words (and any leading space before them).
        text = result.text
        if not any(ch.isalnum() for ch in leftover):
            text = ""
        return SpeechSanitizeResult(text=text, emoji=result.emoji)
