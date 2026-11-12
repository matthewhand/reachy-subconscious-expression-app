"""Keep chat tools + system prompt byte-stable so llama.cpp can cache them.

LM Studio and llama.cpp reuse a prompt-cache prefix only when the bytes
ahead of the growing conversation match. Timestamps, pending-notification
addenda, and other per-turn state are split out and attached to the last
user message instead of the system prompt.
"""
from __future__ import annotations

import re
from typing import Any

# Headings whose whole section is live context, not a stable prefix.
_VOLATILE_HEADING = re.compile(
    r"(?i)^##\s+(pending notifications|live context|current time|"
    r"current date|clock)\b"
)

# A single system-prompt line that names the clock or carries an ISO stamp.
_VOLATILE_LINE = re.compile(
    r"(?i)(\bcurrent\s+time\b|\bcurrent\s+date\b|"
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2})"
)


def _join(lines: list[str]) -> str:
    return "\n".join(lines).strip()


def split_stable_and_volatile(text: str) -> tuple[str, str]:
    """Return ``(cacheable_system, live_context)``.

    Tool-index headings and speaker-tag guidance stay in the stable half.
    """
    lines = (text or "").splitlines()
    stable: list[str] = []
    volatile: list[str] = []
    i = 0
    while i < len(lines):
        raw = lines[i]
        stripped = raw.strip()
        if _VOLATILE_HEADING.match(stripped):
            volatile.append(raw)
            i += 1
            while i < len(lines):
                nxt = lines[i]
                nxt_s = nxt.strip()
                if nxt_s.startswith("## ") and not _VOLATILE_HEADING.match(nxt_s):
                    break
                volatile.append(nxt)
                i += 1
            continue
        if stripped and _VOLATILE_LINE.search(stripped):
            volatile.append(raw)
            i += 1
            continue
        stable.append(raw)
        i += 1
    return _join(stable), _join(volatile)


def attach_volatile_to_last_user(
    messages: list[dict[str, Any]],
    volatile: str,
) -> list[dict[str, Any]]:
    """Copy ``messages`` and append live context to the last user turn.

    If there is no user message, leave ``messages`` unchanged — do not
    invent a user turn that would look like the utterance.
    """
    out = [dict(m) for m in messages]
    text = (volatile or "").strip()
    if not text:
        return out
    suffix = text if text.startswith("## ") else f"## Live context\n{text}"
    for msg in reversed(out):
        if msg.get("role") == "user":
            body = str(msg.get("content") or "").rstrip()
            msg["content"] = f"{body}\n\n{suffix}\n" if body else f"{suffix}\n"
            return out
    # No user turn — do not invent one; keep volatile off the prefix.
    return out


def cacheable_prefix(payload: dict[str, Any]) -> dict[str, Any]:
    """The tools + system slice llama.cpp can cache. History is excluded."""
    system = ""
    for msg in payload.get("messages") or []:
        if msg.get("role") == "system":
            system = msg.get("content") or ""
            break
    return {
        "system": system,
        "tools": list(payload.get("tools") or []),
    }
