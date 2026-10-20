"""Per-wake-word acceptance gates (issue #85).

A detection that fails a gate is logged and dropped: no ledger row, no
mode change, no motor wake, no animation, no chat. Rules live in a small
table so a new flag does not scatter special cases through the listener
or the guardian.

``hey_mycroft`` exists only for the OpenAI Realtime test path. It is
ignored unless the realtime budget guard's one-shot arm is currently
live. Other bundled words have no extra gate.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from .mode_map import normalize_wake_model

log = logging.getLogger("wake-gating")


@dataclass(frozen=True)
class WakeGate:
    """Acceptance flags for one wake-word. Absent table entries use defaults."""

    requires_armed_realtime: bool = False


# Data-driven. Add a row (or a field) here rather than a new ``if name ==``.
WAKE_GATES: dict[str, WakeGate] = {
    "hey_mycroft": WakeGate(requires_armed_realtime=True),
}


def gate_for(model_name: str) -> WakeGate:
    """Return the gate for ``model_name`` (aliases / case folded)."""
    return WAKE_GATES.get(normalize_wake_model(model_name), WakeGate())


def _realtime_armed(clock: Callable[[], float] | None = None) -> bool:
    """True when the one-shot realtime arm file is live.

    Fail closed: if the guard cannot be consulted, gated words stay
    ignored. Never opens a session.
    """
    try:
        from ..conversation import realtime_guard as rg
        rec = rg.arm_status() if clock is None else rg.arm_status(clock=clock)
        return rec is not None
    except Exception:
        log.debug("realtime arm_status failed; treating as unarmed", exc_info=True)
        return False


def accept_wake(
    model_name: str,
    *,
    armed: bool | None = None,
    clock: Callable[[], float] | None = None,
) -> bool:
    """True if this detection should proceed.

    ``armed`` is injectable so tests never open an OpenAI session or
    touch the live arm file. ``None`` reads ``realtime_guard.arm_status``.
    """
    gate = gate_for(model_name)
    if not gate.requires_armed_realtime:
        return True
    if armed is None:
        armed = _realtime_armed(clock)
    return bool(armed)
