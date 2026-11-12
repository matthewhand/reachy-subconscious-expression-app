"""Keep an internal cue from being spoken back as the robot's reply.

Some prompts are not things a person said. The guardian's wave hello, for
example, is a stage direction in parentheses that is sent as a user turn so
the chat model answers it. A small model can restate the direction instead
of following it ("Greet them warmly and ask what they would like to talk
about."). That restatement must never reach the speaker.

The check is deliberately narrow: it only applies on turns whose user text is
a parenthesised cue, and only flags a sentence when nearly all of its words
come from the cue AND it either talks about the listener in the third person
or opens with one of the cue's instruction verbs. A real greeting addresses
the listener as "you", so it is not flagged.
"""

from __future__ import annotations

import re

_CUE = re.compile(r"^\s*\((?P<body>[^()]{12,})\)\s*$", re.S)
_WORD = re.compile(r"[a-z]+(?:'[a-z]+)?")
_THIRD_PERSON = frozenset({"them", "they", "their", "someone", "somebody"})
_INSTRUCTION_VERBS = frozenset({"greet", "ask", "say", "tell", "reply", "respond"})
_MIN_WORDS = 4
_MIN_OVERLAP = 0.8


def internal_directive(user_text: str | None) -> str | None:
    """Return the cue body when ``user_text`` is a parenthesised internal cue."""
    if not user_text:
        return None
    m = _CUE.match(user_text)
    return m.group("body").strip() if m else None


def _words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def restates_directive(sentence: str, directive: str | None) -> bool:
    """True when ``sentence`` restates ``directive`` instead of following it."""
    if not directive or not sentence:
        return False
    words = _words(sentence)
    if len(words) < _MIN_WORDS:
        return False
    cue = set(_words(directive))
    overlap = sum(w in cue for w in words) / len(words)
    if overlap < _MIN_OVERLAP:
        return False
    # A pronoun need not be in the cue: the 80% overlap already ties the
    # sentence to the cue, and a reply to the listener says "you", not "they".
    third_person = any(w in _THIRD_PERSON for w in words)
    instruction = words[0] in _INSTRUCTION_VERBS and words[0] in cue
    return third_person or instruction
