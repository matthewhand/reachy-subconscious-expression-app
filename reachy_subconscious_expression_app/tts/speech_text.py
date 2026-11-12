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

# Hold a URL (or its scheme / www prefix) until the next whitespace so
# streamed ' https' + '://' + host matches whole-text "link".
_INCOMPLETE_SUFFIX = re.compile(
    r"("
    r"\[[^\]]*$"
    r"|\[[^\]]+\]\([^)]*$"
    r"|(?<!\]\()https?(?::/{0,2}\S*)?$"
    r"|(?<!\]\()(?<!\w)htt$"
    r"|(?<!\]\()(?<!\w)ht$"
    r"|(?<!\]\()(?<!\w)h$"
    r"|(?<!https)(?<!http)(?<!\]\()://\S*$"
    r"|(?<!\]\()www\.\S*$"
    r"|(?<!\]\()(?<!\w)www\.?$"
    r"|(?<!\]\()(?<!\w)ww$"
    r"|(?<!\]\()(?<!\w)w$"
    r"|:[a-zA-Z0-9_+-]{0,32}$"
    r")$",
    re.IGNORECASE,
)

# Hold caps so a stray `{` or `*` in prose cannot stall TTS until flush.
_HOLD_JSON = 48
_HOLD_SPAN = 80
_MARKER_ONLY = re.compile(r"[\s*_`~#|>\[\]()]+")
_LIST_MARKER_ONLY = re.compile(r"[ \t]{0,3}(?:[-*+>]|\d+[.)])[ \t]*$")
_LIST_ITEM = re.compile(r"[ \t]{0,3}(?:[-*+>]|\d+[.)])\s+\S")

# Text-form tool calls (Qwen-style XML) and reasoning blocks: dropped with
# their content, never spoken. A stray tag alone is handled by the generic
# tag strip in _strip_markdown.
_TOOL_BLOCK_NAMES = (
    "tool_call", "function", "parameter", "tool_response", "function_call",
    "arg_key", "arg_value", "think",
)
_TOOL_OPEN = re.compile(
    r"<\s*(" + "|".join(_TOOL_BLOCK_NAMES) + r")\b[^>]*>", re.IGNORECASE,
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


def _mask_tokens(s: str, tokens: tuple[str, ...]) -> str:
    out = s
    for tok in tokens:
        out = out.replace(tok, " " * len(tok))
    return out


def _count_lone(s: str, single: str, multi: tuple[str, ...]) -> int:
    return _mask_tokens(s, multi).count(single)


def _rfind_lone(s: str, single: str, multi: tuple[str, ...]) -> int:
    return _mask_tokens(s, multi).rfind(single)


def _hold_from(buf: str, idx: int, cap: int) -> tuple[str, str] | None:
    if idx < 0:
        return None
    while idx > 0 and buf[idx - 1] in " \t":
        idx -= 1
    hold = buf[idx:]
    if "\n" in hold or len(hold) > cap:
        return None
    return buf[:idx], hold


def _hold_suffix_from(buf: str, idx: int) -> tuple[str, str]:
    """Hold ``buf[idx:]`` plus any immediate leading spaces (no length cap)."""
    while idx > 0 and buf[idx - 1] in " \t":
        idx -= 1
    return buf[:idx], buf[idx:]


def _hold_marker_from(buf: str, idx: int) -> tuple[str, str]:
    """Hold a fence / tick / tilde plus a preceding newline so it is one chunk."""
    while idx > 0 and buf[idx - 1] in " \t":
        idx -= 1
    if idx > 0 and buf[idx - 1] == "\n":
        idx -= 1
        while idx > 0 and buf[idx - 1] in " \t":
            idx -= 1
    return buf[:idx], buf[idx:]


def _split_trailing_emoji(buf: str) -> tuple[str, str] | None:
    """Hold a trailing emoji (and VS16 / ZWJ) so the grapheme can complete."""
    if not buf:
        return None
    last = None
    for m in _EMOJI_ONE.finditer(buf):
        last = m
    if last is not None and last.end() == len(buf):
        return _hold_suffix_from(buf, last.start())
    if buf[-1] in "\uFE0F\u200d":
        return _hold_suffix_from(buf, len(buf) - 1)
    return None


def _looks_like_json_prefix(s: str) -> bool:
    rest = (s or "").lstrip()
    if not rest or rest[0] not in "{[":
        return False
    nxt = rest[1:].lstrip()[:1]
    return nxt in "\"[{0123456789-tfn"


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


def _tool_block_end(text: str, m: re.Match[str]) -> int:
    """End index of the block opened by ``m``, or -1 while it is unclosed."""
    name = re.escape(m.group(1))
    tag = re.compile(r"<\s*(/?)\s*" + name + r"\b[^>]*>", re.IGNORECASE)
    depth = 1
    pos = m.end()
    while True:
        t = tag.search(text, pos)
        if not t:
            return -1
        depth += -1 if t.group(1) else 1
        pos = t.end()
        if depth == 0:
            return pos


def _first_open_tool_block(text: str) -> int:
    """Index of the first tool/think block that is not closed yet, else -1."""
    pos = 0
    while True:
        m = _TOOL_OPEN.search(text, pos)
        if not m:
            return -1
        if m.group(0).rstrip(">").rstrip().endswith("/"):
            pos = m.end()
            continue
        end = _tool_block_end(text, m)
        if end < 0:
            return m.start()
        pos = end


def _drop_tool_blocks(text: str) -> str:
    """Remove tool-call / think blocks with their content.

    An unclosed block runs to the end of the text and is dropped too (fail
    closed): streaming holds it in carry, so this only bites on flush or on a
    one-shot sanitize of a truncated reply.
    """
    out: list[str] = []
    pos = 0
    while True:
        m = _TOOL_OPEN.search(text, pos)
        if not m:
            out.append(text[pos:])
            return "".join(out)
        out.append(text[pos:m.start()])
        if m.group(0).rstrip(">").rstrip().endswith("/"):
            pos = m.end()
            continue
        end = _tool_block_end(text, m)
        if end < 0:
            return "".join(out)
        out.append("\n")
        pos = end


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


def _drop_stage_directions_once(text: str, *, line_start: bool) -> str:
    """One LTR pass: edge checks use the already-cleaned prefix."""
    out: list[str] = []
    last = 0
    for m in _STAGE_DIR.finditer(text):
        out.append(text[last:m.start()])
        inner = m.group(1).strip()
        before = "".join(out).rstrip()
        # A mid-line chunk that is only `` *really*`` is not standalone —
        # the leading space is sentence context, not a new line.
        if not line_start and not before:
            before = " "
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


def _drop_stage_directions(text: str, *, line_start: bool = True) -> str:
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
        cur = _drop_stage_directions_once(cur, line_start=line_start)
    return cur


def _apply_block_markup(text: str) -> str:
    """Line-start-only rules: lists, headings, quotes, rules."""
    t = text
    t = re.sub(r"(?m)^\s{0,3}(?:[-*_]){3,}\s*$", " ", t)
    t = re.sub(r"(?m)^\s{0,3}#{1,6}\s+", "", t)
    t = re.sub(r"(?m)^\s{0,3}>\s?", "", t)
    t = re.sub(r"(?m)^\s*\|?(?:\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?\s*$", " ", t)
    t = re.sub(r"(?m)^\s{0,3}[-*+]\s+", "", t)
    t = re.sub(r"(?m)^\s{0,3}\d+[.)]\s+", "", t)
    t = re.sub(r"(?m)^\s*#+\s*", "", t)
    return t


def _strip_markdown(text: str, *, line_start: bool = True) -> str:
    t = _drop_tool_blocks(text)
    t = re.sub(r"```[\w+-]*\r?\n[\s\S]*?```", " ", t)
    t = re.sub(r"~~~[\w+-]*\r?\n[\s\S]*?~~~", " ", t)
    t = re.sub(r"(?m)^\s*(```[\w+-]*|~~~)\s*$", " ", t)
    t = re.sub(r"</?[^>]+>", " ", t)
    t = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)
    t = re.sub(r"<https?://[^>]+>", " link ", t, flags=re.IGNORECASE)
    t = re.sub(r"https?://[^\s<>\]]+|www\.[^\s<>\]]+", " link ", t, flags=re.IGNORECASE)
    if line_start:
        t = _apply_block_markup(t)
    else:
        nl = t.find("\n")
        if nl >= 0:
            t = t[:nl + 1] + _apply_block_markup(t[nl + 1:])
    t = re.sub(r"\s*\|\s*", ", ", t)
    t = re.sub(r"\*\*\*(.+?)\*\*\*", r"\1", t)
    t = re.sub(r"___(.+?)___", r"\1", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"\1", t)
    t = re.sub(r"__(.+?)__", r"\1", t)
    t = re.sub(r"~~(.+?)~~", r"\1", t)
    t = re.sub(r"`([^`]+)`", r"\1", t)
    t = _drop_stage_directions(t, line_start=line_start)
    t = re.sub(r"(?<![\w*])\*(?!\s)([^*]+?)(?<!\s)\*(?![\w*])", r"\1", t)
    t = re.sub(r"(?<![\w_])_(?!\s)([^_]+?)(?<!\s)_(?![\w_])", r"\1", t)
    t = re.sub(r"(?<!\w)\*{1,3}(?=\w)", "", t)
    t = re.sub(r"(?<=\w)\*{1,3}(?!\w)", "", t)
    t = re.sub(r"(?<!\w)_{1,3}(?=\w)", "", t)
    t = re.sub(r"(?<=\w)_{1,3}(?!\w)", "", t)
    t = re.sub(r":[a-zA-Z0-9_+-]+:", " ", t)
    t = re.sub(r"(\d)\s*[*×]\s*(\d)", r"\1 times \2", t)
    t = re.sub(r"(?<!\w)[*_~`#|]+(?!\w)", " ", t)
    return t


def _collapse_ws(text: str, *, trim: bool = True) -> str:
    t = re.sub(r"\n{2,}", " ", text)
    t = re.sub(r"\n", ", ", t)
    t = _MULTI_SPACE.sub(" ", t)
    t = re.sub(r"(?:,\s*){2,}", ", ", t)
    if trim:
        return t.strip(" \t,")
    return t


def _sanitize_body(
    text: str, *, trim: bool = True, line_start: bool = True,
) -> SpeechSanitizeResult:
    raw = text or ""
    emoji = _extract_emoji(raw)
    t = _EMOJI_ONE.sub(" ", raw)
    t = _unicode_cleanup(t)
    t = _strip_markdown(t, line_start=line_start)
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


def _split_incomplete(buf: str, *, at_line_start: bool = True) -> tuple[str, str]:
    """Hold a suffix that may be an unfinished markdown construct."""
    if not buf:
        return "", ""
    # An unclosed tool-call block is held whole (no cap): its content must
    # never be spoken. flush() drops it if the closer never arrives.
    idx = _first_open_tool_block(buf)
    if idx >= 0:
        return buf[:idx], buf[idx:]
    # A split tag must stay intact before markdown suffix rules can peel
    # off its underscore or trailing digits (for example "<tool_").
    tag = re.search(r"<[^<>]*$", buf)
    if tag:
        return buf[:tag.start()], buf[tag.start():]
    if _count_nonoverlap(buf, "```") % 2 == 1:
        return _hold_marker_from(buf, buf.rfind("```"))
    if buf.count("{") > buf.count("}"):
        idx = buf.find("{")
        if idx == 0 or buf[idx - 1].isspace() or buf[idx - 1] in ".!?:":
            hold = _hold_from(buf, idx, _HOLD_JSON)
            if hold and _looks_like_json_prefix(hold[1]):
                return hold
    if buf.count("[") > buf.count("]"):
        idx = buf.find("[")
        if idx == 0 or buf[idx - 1].isspace() or buf[idx - 1] in ".!?:":
            hold = _hold_from(buf, idx, _HOLD_JSON)
            if hold and _looks_like_json_prefix(hold[1]):
                return hold
    # [label] may be followed by (url) — don't emit the brackets yet.
    m = re.search(r"\[[^\]]*\]$", buf)
    if m and not looks_like_json_blob(m.group(0)):
        held = _hold_from(buf, m.start(), _HOLD_SPAN)
        if held:
            return held
    # Hold `-` / `*` / `1.` at a line start until the item text arrives.
    if at_line_start and _LIST_MARKER_ONLY.fullmatch(buf):
        return "", buf
    nl_mark = re.search(r"\n([ \t]{0,3}(?:[-*+>]|\d+[.)])[ \t]*)$", buf)
    if nl_mark:
        return buf[:nl_mark.start() + 1], buf[nl_mark.start() + 1:]
    # *** before ** so a closer like **text*** is not split on the last **.
    for tok in ("***", "___", "**", "__"):
        if _count_nonoverlap(buf, tok) % 2 == 1:
            idx = buf.rfind(tok)
            held = _hold_from(buf, idx, _HOLD_SPAN)
            if held:
                return held
    if _count_lone(buf, "`", ("```",)) % 2 == 1:
        idx = _rfind_lone(buf, "`", ("```",))
        if _hold_from(buf, idx, _HOLD_SPAN):
            return _hold_marker_from(buf, idx)
    # Partial fence opener: `` of ``` must not emit as leftover ticks.
    if buf.endswith("``") and not buf.endswith("```"):
        return _hold_marker_from(buf, len(buf) - 2)
    if _count_nonoverlap(buf, "~~") % 2 == 1:
        idx = buf.rfind("~~")
        if _hold_from(buf, idx, _HOLD_SPAN):
            return _hold_marker_from(buf, idx)
    if buf.endswith("~") and not buf.endswith("~~"):
        return _hold_marker_from(buf, len(buf) - 1)
    # Hold a trailing "_" so snake_case (`hello_` + `world`) stays intact
    # and the I*m-style context prefix sees `o_w`, not a lone `_`.
    if buf.endswith("_") and not buf.endswith("__"):
        return _hold_suffix_from(buf, len(buf) - 1)
    # Unclosed "3 *" must stay with the digit so "3 * 4" becomes "times".
    m = re.search(r"\d(?:\s*[*×]\s*)$", buf)
    if m:
        return buf[:m.start()], buf[m.start():]
    if _count_lone(buf, "*", ("***", "**")) % 2 == 1:
        # A line-start `* item two` is a bullet, not an unclosed stage direction.
        if not (at_line_start and _LIST_ITEM.match(buf)):
            idx = _rfind_lone(buf, "*", ("***", "**"))
            left = buf[:idx].rstrip() if idx >= 0 else ""
            if not (left and left[-1].isdigit()):
                held = _hold_from(buf, idx, _HOLD_SPAN)
                if held:
                    return held
    # A trailing "#" may be "#1" once the next token arrives.
    m = re.search(r"[ \t]*#$", buf)
    if m:
        return buf[:m.start()], buf[m.start():]
    m = _INCOMPLETE_SUFFIX.search(buf)
    if m:
        # Do not pull a preceding space into the hold: "# H" + "ello"
        # would strip the heading and leave a leading spoken space.
        return buf[:m.start()], buf[m.start():]
    # Hold a short trailing integer (and its following spaces) so the
    # next token can complete "3 * 4" even when `*` is its own chunk.
    m = re.search(r"(?<![\d.])\d{1,4}[ \t]*$", buf)
    if m:
        left = buf[:m.start()].rstrip()
        if not (left and left[-1] in "*×#_"):
            return buf[:m.start()], buf[m.start():]
    # A lone trailing newline must wait for a second \n (paragraph) or
    # the next line; emitting it now becomes ", " and doubles the pause.
    m = re.search(r"\n+$", buf)
    if m:
        return buf[:m.start()], buf[m.start():]
    held = _split_trailing_emoji(buf)
    if held:
        return held
    return buf, ""


class SpeechTextSanitizer:
    """Incremental sanitizer for sentence-chunked streaming TTS."""

    def __init__(self) -> None:
        self._carry = ""
        self._emoji: list[str] = []
        self._at_line_start = True
        self._prev_raw = ""
        self._last_out = ""

    @property
    def emoji(self) -> tuple[str, ...]:
        return tuple(self._emoji)

    def _sanitize_chunk(self, text: str) -> SpeechSanitizeResult:
        """Sanitize ``text`` with previous-char context so ``I``+``*m`` == ``I*m``."""
        prefix = ""
        if (
            not self._at_line_start
            and self._prev_raw
            and self._prev_raw[-1].isalnum()
        ):
            prefix = self._prev_raw[-1]
        result = _sanitize_body(
            prefix + text, trim=False, line_start=self._at_line_start,
        )
        out = result.text
        if prefix and out.startswith(prefix):
            out = out[len(prefix):]
        return SpeechSanitizeResult(text=out, emoji=result.emoji)

    def _join_text(self, text: str) -> str:
        """Collapse spaces / comma-pauses that ``_collapse_ws`` would merge."""
        if text.startswith((" ", "\t")) and self._last_out.endswith((" ", "\t")):
            text = text.lstrip(" \t")
        if re.match(r",\s*", text) and re.search(r",\s*$", self._last_out):
            text = re.sub(r"^,\s*", "", text)
        return text

    def feed(self, chunk: str) -> SpeechSanitizeResult:
        buf = self._carry + (chunk or "")
        safe, self._carry = _split_incomplete(
            buf, at_line_start=self._at_line_start,
        )
        if safe == "":
            return SpeechSanitizeResult(text="", emoji=())
        result = self._sanitize_chunk(safe)
        if safe:
            self._prev_raw = safe
        self._at_line_start = safe.endswith("\n")
        self._emoji.extend(result.emoji)
        if self._emoji:
            _publish(tuple(self._emoji))
        text = result.text
        # Dropped stage-direction / markup that collapsed to spaces would
        # double up with the next token's leading space ("Sure!  Let's").
        if text.strip(" \t,") == "" and any(ch in safe for ch in "*`~"):
            text = ""
        text = self._join_text(text)
        if text:
            self._last_out = text
        return SpeechSanitizeResult(text=text, emoji=result.emoji)

    def discard_open_tool_block(self) -> None:
        """Drop a held, unclosed tool-call block from carry.

        Used when the stream ends with native tool calls: carry is kept for
        the follow-up completion, but a text-form tool block must not stay
        open across it (it would swallow the follow-up reply).
        """
        idx = _first_open_tool_block(self._carry)
        if idx >= 0:
            self._carry = self._carry[:idx]

    def flush(self) -> SpeechSanitizeResult:
        leftover = self._carry
        self._carry = ""
        if leftover == "":
            return SpeechSanitizeResult(text="", emoji=())
        result = self._sanitize_chunk(leftover)
        self._emoji.extend(result.emoji)
        if self._emoji:
            _publish(tuple(self._emoji))
        text = result.text
        if not any(ch.isalnum() for ch in leftover):
            # Marker-only leftover (`***`, ```) — keep trailing punctuation
            # so ``***both***.`` still ends with a period. Drop emoji / VS16.
            text = _MARKER_ONLY.sub("", leftover)
            text = _EMOJI_ONE.sub("", text)
            text = text.replace("\uFE0F", "").replace("\u200d", "")
        elif (
            self._at_line_start
            and _LIST_ITEM.match(leftover)
        ):
            # Held `* item two` — keep the space after the marker.
            text = result.text
        elif _count_lone(leftover, "*", ("***", "**")) % 2 == 1:
            inner = leftover.lstrip().lstrip("*").strip()
            first = re.sub(r"[^A-Za-z]", "", (inner.split() or [""])[0]).lower()
            verbish = first.endswith(("ing", "ed")) or (
                first.endswith("s") and not first.endswith("ss") and len(first) > 2
            )
            if verbish and not _LIST_ITEM.match(leftover):
                text = ""
        text = self._join_text(text)
        if text:
            self._last_out = text
        return SpeechSanitizeResult(text=text, emoji=result.emoji)
