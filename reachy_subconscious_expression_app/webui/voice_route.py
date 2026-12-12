"""Read-only, bounded vocabulary for the split UI's voice inspector.

Configured voice mode may differ from the running worker's chosen route.
Never infer an active provider, fallback cause or billing from a preference.
"""

from __future__ import annotations

import math
import time

from ..core import live_contracts, user_settings

_NAMES = {
    "local": "Local pipeline", "auto": "Pipecat auto", "diarize": "Speaker-aware",
    "pipecat_fast": "Pipecat", "pipecat": "Pipecat", "haru": "Haru", "gpt_live": "GPT-Live",
}
_CONNECTED = {"pipecat_connected": "pipecat", "haru_connected": "haru", "fallback_connected": "gpt_live"}
_REASONS = {
    "haru_connecting": "Connecting to Haru",
    "haru_blocked": "Haru unavailable or blocked",
    "haru_failed": "Haru unavailable",
    "fallback_connecting": "Haru failed · connecting to fallback",
    "fallback_connected": "Haru failed",
    "fallback_failed": "Fallback unavailable",
    "fallback_ended": "Fallback ended",
    "worker_error": "Voice worker error",
}


def voice_route() -> dict:
    """Only publish confirmed paths from the live snapshot. Never echo provider text or URLs."""
    route = {
        "preferred": _NAMES.get(user_settings.get("voice_mode")),
        "active": None, "reason": None, "latency_ms": None,
    }
    record = live_contracts.read_voice_path()
    if not record or record.get("reason") == "stale":
        return route
    try:
        age = time.time() - float(record["updated_at"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return route
    if not math.isfinite(age) or age < 0 or record.get("pipeline_error"):
        return route
    status, path = record.get("worker_status"), record.get("voice_path")
    if not isinstance(path, str):
        return route
    if age > live_contracts.voice_path_stale_s():
        # read_voice_path rejects dead writers. Connected workers write on
        # transitions, not every minute. Never extend transient diagnostics.
        pid = record.get("pid")
        if type(pid) is not int or pid <= 0:
            return route
        if status is not None and (not isinstance(status, str) or _CONNECTED.get(status) != path):
            return route
    if isinstance(status, str):
        route["reason"] = _REASONS.get(status)
        if _CONNECTED.get(status) == path:
            route["active"] = _NAMES.get(path)
    elif status is None and record.get("reason") == "live":
        if path in ("local", "diarize", "pipecat", "haru"):
            route["active"] = _NAMES[path]
    return route
