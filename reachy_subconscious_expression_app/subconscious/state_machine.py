"""Robot state machine.

Threading rules (DESIGN.md):
- Guardian writes on lifecycle transitions (SLEEPING ↔ IDLE).
- Conscious writes on VAD + backend events (IDLE / LISTENING / THINKING / SPEAKING / MUTED).
- Subconscious reads only.

Implemented as an atomic enum write protected by a Lock so multiple writers
don't race. Transition validity is enforced — invalid transitions log a
warning and return False without changing state.
"""

from __future__ import annotations

import logging
import threading
import time
from enum import Enum
from typing import Callable

log = logging.getLogger("state")


class State(str, Enum):
    SLEEPING = "SLEEPING"
    IDLE = "IDLE"
    LISTENING = "LISTENING"
    THINKING = "THINKING"
    SPEAKING = "SPEAKING"
    MUTED = "MUTED"


# Allowed transitions. Keep this conservative — every motion the system can
# make at the lifecycle level should be in here.
VALID_TRANSITIONS: dict[State, set[State]] = {
    State.SLEEPING: {State.IDLE},  # only wake-event leaves sleep
    State.IDLE: {State.LISTENING, State.MUTED, State.SLEEPING},
    State.LISTENING: {State.IDLE, State.THINKING, State.MUTED, State.SLEEPING},
    State.THINKING: {State.SPEAKING, State.IDLE, State.MUTED, State.SLEEPING},
    State.SPEAKING: {State.IDLE, State.LISTENING, State.MUTED, State.SLEEPING},
    State.MUTED: {State.IDLE, State.LISTENING, State.SLEEPING},
}


class StateMachine:
    """Thread-safe state holder + transition log."""

    def __init__(self, initial: State = State.IDLE) -> None:
        self._state = initial
        self._lock = threading.Lock()
        self._listeners: list[Callable[[State, State], None]] = []
        # Bounded transition history for the WebUI signals tab.
        self._history: list[tuple[float, State, State, str]] = []

    @property
    def current(self) -> State:
        return self._state

    def transition(self, target: State, *, reason: str = "") -> bool:
        """Attempt a transition. Returns True if it happened."""
        with self._lock:
            cur = self._state
            if target == cur:
                return True
            if target not in VALID_TRANSITIONS.get(cur, set()):
                log.warning("invalid transition %s -> %s rejected (reason=%r)",
                            cur.value, target.value, reason)
                return False
            self._state = target
            self._history.append((time.time(), cur, target, reason))
            # bound history at 50
            self._history = self._history[-50:]

        log.info("state %s -> %s (%s)", cur.value, target.value, reason or "—")
        for cb in self._listeners:
            try:
                cb(cur, target)
            except Exception:
                log.exception("state listener raised")
        return True

    def on_change(self, cb: Callable[[State, State], None]) -> None:
        self._listeners.append(cb)

    def history(self, limit: int = 10) -> list[dict]:
        with self._lock:
            return [
                {"ts": ts, "from": f.value, "to": t.value, "reason": r}
                for (ts, f, t, r) in self._history[-limit:]
            ]
