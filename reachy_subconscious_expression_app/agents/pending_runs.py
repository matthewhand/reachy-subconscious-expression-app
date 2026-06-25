"""Persistent store for async Hermes run IDs (fire-and-forget + callback).

Written by ``SubmitAgentTaskTool`` (conscious/conv_agent_tool) on submit;
polled by guardian's ``_agent_run_watcher_loop`` which calls ``remove()``
once a run reaches a terminal state and enqueues a notification.

State file is a plain JSON list so it can be inspected / hand-edited.
Writes use the same atomic tmp+fsync+replace pattern as the rest of the
persistent-state layer to survive Pi power-loss.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import time
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("agents.pending_runs")

_DEFAULT_PATH = persistent_path(
    "REACHY_PENDING_AGENT_RUNS_PATH", "pending_agent_runs.json"
)


def _path() -> Path:
    return _DEFAULT_PATH


# --------------------------------------------------------------------------- #
# Public API                                                                    #
# --------------------------------------------------------------------------- #

def append(run_id: str, task_summary: str) -> None:
    """Record a newly submitted run.  ``task_summary`` is truncated to 120 chars
    for the notification label — full task text lives on the Hermes server."""
    # TODO: flock the file around read-modify-write so a concurrent conv
    # submit and guardian remove can't interleave and lose an entry. Low
    # probability on the Pi (single-core-ish workload) but not impossible.
    runs = _read()
    runs.append({
        "run_id": run_id,
        "task_summary": task_summary[:120],
        "submitted_at": time.time(),
    })
    _write(runs)
    log.info("pending_runs: appended run_id=%s (%d pending)", run_id, len(runs))


def remove(run_id: str) -> None:
    """Remove a run that has reached a terminal state."""
    before = _read()
    after = [r for r in before if r.get("run_id") != run_id]
    if len(after) != len(before):
        _write(after)
        log.debug("pending_runs: removed run_id=%s (%d remaining)", run_id, len(after))


def read_all() -> list[dict]:
    """Return all pending runs (non-destructive)."""
    # TODO: prune entries older than a configurable max_age_s (e.g. 2 h).
    # A run whose Hermes server crashed or whose network partitioned will
    # accumulate here forever. Add a submitted_at GC pass in the watcher.
    return _read()


def clear() -> None:
    """Wipe the pending list (e.g. for testing or operator reset)."""
    _write([])


# --------------------------------------------------------------------------- #
# Internal                                                                      #
# --------------------------------------------------------------------------- #

def _read() -> list[dict]:
    p = _path()
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        log.warning("pending_runs: corrupt state file — resetting", exc_info=True)
        return []


def _write(runs: list[dict]) -> None:
    p = _path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=".pr-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(json.dumps(runs, indent=None))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, p)
        finally:
            try:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            except OSError:
                pass
    except Exception:
        log.warning("pending_runs: write failed", exc_info=True)
