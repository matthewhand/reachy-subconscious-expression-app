"""Pi CPU budget helpers (issue #56, C8).

The CM4 has four cores. During a chat, on-board STT (faster-whisper) and the
chat pose tracker (YOLOv8n-pose via torch) used to run flat out at the same
time, torch on every core plus whisper on four threads. Under that contention
a short utterance took about 6 s to transcribe.

Two levers live here:

* ``heavy_inference(kind)`` is a context manager that latency-critical
  conversation work (STT, waiting for the LLM's first tokens) wraps itself in.
  ``busy()`` tells background vision loops to back off while any is active
  (plus a short grace period), so the conversation gets the cores.
* ``cap_torch_threads()`` limits torch intra-op threads (default 2,
  ``REACHY_TORCH_THREADS``) before a vision model is loaded.

All state is in-process. The folded app runs the guardian (tracker) and the
conversation pipeline in one process. Nothing here raises.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import contextmanager
from typing import Iterator

log = logging.getLogger("core.cpu_budget")

TORCH_THREADS_ENV = "REACHY_TORCH_THREADS"
DEFAULT_TORCH_THREADS = 2
# Keep vision backed off this long after the last heavy phase ends: a reply's
# first TTS chunk and the next STT usually follow within a beat.
GRACE_S = 0.5

_lock = threading.Lock()
_active: dict[str, int] = {}
_last_end = 0.0
_torch_capped = False


@contextmanager
def heavy_inference(kind: str = "stt") -> Iterator[None]:
    global _last_end
    with _lock:
        _active[kind] = _active.get(kind, 0) + 1
    try:
        yield
    finally:
        with _lock:
            n = _active.get(kind, 1) - 1
            if n <= 0:
                _active.pop(kind, None)
            else:
                _active[kind] = n
            _last_end = time.monotonic()


def busy(grace_s: float = GRACE_S, now: float | None = None) -> bool:
    """True while any heavy phase is active, or ended < ``grace_s`` ago."""
    with _lock:
        if _active:
            return True
        last = _last_end
    if last <= 0:
        return False
    t = time.monotonic() if now is None else now
    return (t - last) < grace_s


def active_kinds() -> list[str]:
    with _lock:
        return sorted(_active)


def torch_threads() -> int:
    cores = os.cpu_count() or DEFAULT_TORCH_THREADS
    try:
        n = int(os.environ.get(TORCH_THREADS_ENV, DEFAULT_TORCH_THREADS))
    except ValueError:
        n = DEFAULT_TORCH_THREADS
    return max(1, min(n, cores))


def cap_torch_threads() -> int | None:
    """Idempotently cap torch intra-op threads. Returns the cap applied, or
    None if torch is unavailable."""
    global _torch_capped
    n = torch_threads()
    if _torch_capped:
        return n
    try:
        import torch  # heavy; only called right before a vision model loads
        torch.set_num_threads(n)
        _torch_capped = True
        log.info("cpu_budget: torch intra-op threads capped at %d", n)
        return n
    except Exception:
        log.debug("cpu_budget: torch thread cap skipped", exc_info=True)
        return None


def _reset_for_tests() -> None:
    global _last_end, _torch_capped
    with _lock:
        _active.clear()
        _last_end = 0.0
    _torch_capped = False
