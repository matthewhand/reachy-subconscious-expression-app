"""In-memory + persistent live active agent run tracker.

Tracks running agent tasks (voice conversation tools, sync webui runs,
and async background runs) in real time so the UI can display live progress.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, List

log = logging.getLogger("agents.tracker")

_lock = threading.Lock()
_active_runs: Dict[str, Dict[str, Any]] = {}


def track_start(
    run_id: str,
    agent_name: str,
    task_summary: str,
    mode: str = "sync",
) -> None:
    """Record an agent run starting."""
    with _lock:
        _active_runs[run_id] = {
            "run_id": run_id,
            "agent": agent_name or "hermes",
            "task": (task_summary or "")[:120],
            "mode": mode,
            "started_at": time.time(),
            "status": "running",
        }
    log.info("Agent run started: %s on %s (%s)", run_id, agent_name, mode)


def track_finish(run_id: str) -> None:
    """Record an agent run finished."""
    with _lock:
        _active_runs.pop(run_id, None)
    log.info("Agent run finished: %s", run_id)


def list_active_runs() -> List[Dict[str, Any]]:
    """Return all currently running agent executions with elapsed times."""
    now = time.time()
    res: List[Dict[str, Any]] = []
    with _lock:
        stale = [k for k, v in _active_runs.items() if (now - float(v.get("started_at", now))) > 600]
        for k in stale:
            _active_runs.pop(k, None)

        for v in list(_active_runs.values()):
            elapsed = round(now - float(v.get("started_at", now)), 1)
            item = dict(v)
            item["elapsed_s"] = elapsed
            res.append(item)

    try:
        from . import pending_runs
        for pr in pending_runs.read_all():
            pr_id = pr.get("run_id", "")
            if pr_id and not any(r["run_id"] == pr_id for r in res):
                ts = pr.get("submitted_at", now)
                res.append({
                    "run_id": pr_id,
                    "agent": pr.get("agent_name", "hermes"),
                    "task": pr.get("task_summary", ""),
                    "mode": "async",
                    "started_at": ts,
                    "elapsed_s": round(now - float(ts), 1),
                    "status": "pending",
                })
    except Exception as e:
        log.debug("Failed reading pending_runs in tracker: %s", e)

    return res
