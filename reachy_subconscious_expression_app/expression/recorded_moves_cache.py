"""One ``RecordedMoves`` per dataset per process (#205).

Parsing the emotion library is ~80 JSON files; the planner (primitives) and the
motion executor each built their own copy, so the first chat after a restart
paid the parse twice while holding the GIL (14% of guardian samples in the
r204b profile, starving the asyncio loop that carries the Pipecat session).
"""
from __future__ import annotations

import threading

_cache: dict[str, object] = {}
_lock = threading.Lock()


def get_recorded_moves(dataset: str):
    """Return the shared ``RecordedMoves`` for ``dataset``, loading it once."""
    moves = _cache.get(dataset)
    if moves is not None:
        return moves
    with _lock:
        moves = _cache.get(dataset)
        if moves is None:
            from reachy_mini.motion.recorded_move import RecordedMoves
            moves = RecordedMoves(dataset)
            _cache[dataset] = moves
    return moves
