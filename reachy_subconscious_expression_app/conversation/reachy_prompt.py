"""Reachy's own short session prompt (persona + embodiment + tools).

The vendor ``default_prompt.txt`` is a generic conversation-app script.
Local chat must not load that as the system prompt: it is long (latency)
and it lets the model deny having a body. This module is the contract
``get_session_instructions()`` and the local pipeline must honour.
"""
from __future__ import annotations

# Placeholder: real contract lands after the failing tests.
REACHY_SESSION_INSTRUCTIONS = (
    "You are Reachy, a friendly, expressive, and helpful robot assistant. "
    "Keep your responses conversational, concise, and natural."
)


def session_instructions() -> str:
    return REACHY_SESSION_INSTRUCTIONS


def has_reachy_contract(text: str) -> bool:
    return False


def ensure_reachy_contract(raw: str) -> str:
    return raw or session_instructions()


def install() -> bool:
    return False
