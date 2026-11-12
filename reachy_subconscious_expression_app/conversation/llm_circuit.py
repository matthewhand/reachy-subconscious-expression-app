"""Chat and expression LLM circuit breakers (issues #161 / #162).

After three consecutive HTTP 429 or 5xx outcomes on one path, skip
further calls on *that* path for Retry-After seconds, or 60 s when the
proxy did not send one. Expression failures do not open the chat
breaker, and chat failures do not open the expression breaker.
Connection errors do not trip either.
"""

from __future__ import annotations

import random
import time
from typing import Optional

THRESHOLD = 3
DEFAULT_OPEN_S = 60.0
BACKOFF_CAP_S = 4.0
MOMENT_LINE = "I need a moment."


def http_backoff_s(
    attempt: int,
    retry_after: float | None = None,
    *,
    jitter: float | None = None,
) -> float:
    """Honour Retry-After; otherwise 1 s, 2 s, 4 s plus jitter, capped."""
    if retry_after is not None and retry_after > 0:
        return min(float(retry_after), BACKOFF_CAP_S)
    exp = max(0, int(attempt) - 1)
    base = min(BACKOFF_CAP_S, float(2 ** exp))
    if jitter is None:
        jitter = random.uniform(0.0, 0.2 * base)
    return base + max(0.0, float(jitter))


def in_quiet_or_night() -> bool:
    """True during the night-volume / quiet-hours window."""
    try:
        from ..audio import night_volume
        return night_volume.status().get("phase") == "night"
    except Exception:
        return False


class LlmCircuit:
    def __init__(self, now=time.monotonic) -> None:
        self._now = now
        self.consecutive_http = 0
        self.open_until = 0.0
        self._moment_said = False

    def reset(self) -> None:
        self.consecutive_http = 0
        self.open_until = 0.0
        self._moment_said = False

    def note_success(self) -> None:
        self.consecutive_http = 0
        self.open_until = 0.0
        self._moment_said = False

    def note_http_failure(self, retry_after: float | None = None) -> None:
        self.consecutive_http += 1
        if self.consecutive_http < THRESHOLD:
            return
        hold = DEFAULT_OPEN_S
        if retry_after is not None and retry_after > 0:
            hold = float(retry_after)
        self.open_until = self._now() + hold
        self._moment_said = False

    def is_open(self) -> bool:
        if self.open_until <= 0:
            return False
        if self._now() >= self.open_until:
            self.open_until = 0.0
            self.consecutive_http = 0
            return False
        return True

    def consume_moment_line(self) -> bool:
        """True once per open window, if we may speak."""
        if not self.is_open() or self._moment_said or in_quiet_or_night():
            return False
        self._moment_said = True
        return True


_chat_circuit = LlmCircuit()
_expression_circuit = LlmCircuit()


def get_circuit() -> LlmCircuit:
    return _chat_circuit


def get_expression_circuit() -> LlmCircuit:
    return _expression_circuit


def note_http_error_from_exc(exc: BaseException) -> None:
    """Record a 429/5xx from an expression-LLM exception, if present."""
    status = getattr(exc, "status_code", None)
    resp = getattr(exc, "response", None)
    if status is None and resp is not None:
        status = getattr(resp, "status_code", None)
    try:
        status_i = int(status)
    except (TypeError, ValueError):
        return
    if status_i != 429 and not (500 <= status_i <= 599):
        return
    raw = ""
    headers = getattr(resp, "headers", None) if resp is not None else None
    if headers is not None:
        try:
            raw = str(headers.get("retry-after") or headers.get("Retry-After") or "")
        except Exception:
            raw = ""
    retry_after: Optional[float]
    try:
        retry_after = float(raw) if raw.strip() else None
    except ValueError:
        retry_after = None
    get_expression_circuit().note_http_failure(retry_after)
