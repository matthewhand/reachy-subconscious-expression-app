"""Exclusive RAM stacks on the 3.7 GiB Pi.

Wake-word TFLite detectors and YOLO/torch weights do not fit together.
Sleep holds ``WAKEWORD``; Active and Guard hold ``VISION``. ``holder is
None`` means pre-run / tests — either stack may load.

This module is only a token. The orchestrator must unload the other
stack *before* ``acquire`` so a concurrent loader sees the new holder
and refuses. Torch/ultralytics stay imported after a vision unload
(~200 MB); the win is dropping the YOLO weight tensors (~1–3 GB).
"""

from __future__ import annotations

import logging
import threading

log = logging.getLogger("feature-budget")

WAKEWORD = "wakeword"
VISION = "vision"

_lock = threading.Lock()
_holder: str | None = None


def holder() -> str | None:
    """Which exclusive stack currently owns the RAM, or None."""
    return _holder


def can_load(stack: str) -> bool:
    """True if ``stack`` may instantiate its heavy models right now."""
    with _lock:
        return _holder is None or _holder == stack


def acquire(stack: str) -> None:
    """Mark ``stack`` as the resident budget. Overwrites the previous holder."""
    global _holder
    with _lock:
        if _holder == stack:
            return
        prev = _holder
        _holder = stack
    log.info("feature budget: %s holds RAM (was %s)", stack, prev)


def release(stack: str) -> None:
    """Clear the holder if it still matches ``stack``."""
    global _holder
    with _lock:
        if _holder != stack:
            return
        _holder = None
    log.info("feature budget: released %s", stack)


def reset() -> None:
    """Tests only — drop the holder so suites cannot leak across cases."""
    global _holder
    with _lock:
        _holder = None
