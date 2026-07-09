"""Persistent store for async Hermes run IDs (fire-and-forget + callback).

Written by ``SubmitAgentTaskTool`` (conscious/conv_agent_tool) on submit;
polled by guardian's ``_agent_run_watcher_loop`` which calls ``remove()``
once a run reaches a terminal state and enqueues a notification.

State file is a plain JSON list so it can be inspected / hand-edited.
Writes use the same atomic tmp+fsync+replace pattern as the rest of the
persistent-state layer to survive Pi power-loss.

RMW is fcntl-locked (D1) so concurrent conv submit + guardian remove cannot
interleave and drop an entry. ``read_all`` also prunes runs older than
``REACHY_PENDING_AGENT_RUNS_MAX_AGE_S`` (default 2 h) (D2).
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from ..core.state_paths import persistent_path

log = logging.getLogger("agents.pending_runs")

_DEFAULT_PATH = persistent_path(
    "REACHY_PENDING_AGENT_RUNS_PATH", "pending_agent_runs.json"
)

# Max age for a pending run before GC (D2). Env override in seconds; <=0 disables.
_DEFAULT_MAX_AGE_S = 2 * 3600


def _path() -> Path:
    return _DEFAULT_PATH


def _max_age_s() -> float:
    raw = os.environ.get("REACHY_PENDING_AGENT_RUNS_MAX_AGE_S", "")
    if raw.strip() == "":
        return float(_DEFAULT_MAX_AGE_S)
    try:
        return float(raw)
    except (TypeError, ValueError):
        return float(_DEFAULT_MAX_AGE_S)


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    """Exclusive flock on a sibling lock file for the duration of a RMW."""
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(path.suffix + ".lock")
    with open(lock_path, "a+", encoding="utf-8") as lf:
        fcntl.flock(lf.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            try:
                fcntl.flock(lf.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass


def _prune(runs: list[dict], *, now: float | None = None) -> list[dict]:
    """Drop entries older than max age (or missing submitted_at when aged)."""
    max_age = _max_age_s()
    if max_age <= 0:
        return runs
    t = now if now is not None else time.time()
    kept: list[dict] = []
    dropped = 0
    for r in runs:
        ts = r.get("submitted_at")
        try:
            age_ok = ts is not None and (t - float(ts)) <= max_age
        except (TypeError, ValueError):
            age_ok = False
        if age_ok:
            kept.append(r)
        else:
            dropped += 1
    if dropped:
        log.info("pending_runs: pruned %d stale run(s) (max_age_s=%.0f)", dropped, max_age)
    return kept


# --------------------------------------------------------------------------- #
# Public API                                                                    #
# --------------------------------------------------------------------------- #

def append(run_id: str, task_summary: str) -> None:
    """Record a newly submitted run.  ``task_summary`` is truncated to 120 chars
    for the notification label — full task text lives on the Hermes server."""
    p = _path()
    with _locked(p):
        runs = _prune(_read_unlocked(p))
        runs.append({
            "run_id": run_id,
            "task_summary": task_summary[:120],
            "submitted_at": time.time(),
        })
        _write_unlocked(p, runs)
    log.info("pending_runs: appended run_id=%s (%d pending)", run_id, len(runs))


def remove(run_id: str) -> None:
    """Remove a run that has reached a terminal state."""
    p = _path()
    with _locked(p):
        before = _read_unlocked(p)
        after = [r for r in before if r.get("run_id") != run_id]
        after = _prune(after)
        if len(after) != len(before):
            _write_unlocked(p, after)
            log.debug("pending_runs: removed run_id=%s (%d remaining)", run_id, len(after))


def read_all() -> list[dict]:
    """Return all pending runs (non-destructive), after age prune."""
    p = _path()
    with _locked(p):
        runs = _prune(_read_unlocked(p))
        # Persist prune so the file does not grow forever on read-only polls.
        _write_unlocked(p, runs)
        return list(runs)


def clear() -> None:
    """Wipe the pending list (e.g. for testing or operator reset)."""
    p = _path()
    with _locked(p):
        _write_unlocked(p, [])


# --------------------------------------------------------------------------- #
# Internal                                                                      #
# --------------------------------------------------------------------------- #

def _read_unlocked(p: Path) -> list[dict]:
    if not p.exists():
        return []
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        log.warning("pending_runs: corrupt state file — resetting", exc_info=True)
        return []


def _write_unlocked(p: Path, runs: list[dict]) -> None:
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


# Back-compat aliases used only if something imported private helpers
def _read() -> list[dict]:
    return read_all()


def _write(runs: list[dict]) -> None:
    p = _path()
    with _locked(p):
        _write_unlocked(p, runs)
