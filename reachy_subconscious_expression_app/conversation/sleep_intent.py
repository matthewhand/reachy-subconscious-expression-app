"""LLM-classified sleep intent when the model skipped go_to_sleep.

No keyword matching on the user utterance. Fail closed on error.
LAN/device only — never a cloud hop.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, Optional

CompleteFn = Callable[[str], Awaitable[str]]


def parse_sleep_verdict(text: str) -> Optional[bool]:
    return None


async def classify_sleep_utterance(
    user_text: str,
    *,
    complete: CompleteFn | None = None,
    scope: str | None = None,
    destination: str | None = None,
) -> Optional[bool]:
    return None


def may_classify(*, scope: str | None, destination: str | None) -> bool:
    return False


def trigger_guardian_sleep(*, reason: str = "sleep intent") -> bool:
    return False
