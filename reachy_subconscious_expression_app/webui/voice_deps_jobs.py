"""In-memory job registry for long-running voice-deps installs (#315).

A tiny thread-safe job map so ``POST /voice/deps/install|uninstall`` can return
``202`` with a job id immediately and the UI can poll
``GET /voice/deps/jobs/{id}`` for progress, instead of blocking the POST for
minutes. The actual pip work still runs via ``asyncio.to_thread``; this module
only tracks state. Fake-friendly: tests inject a fake runner.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

_lock = threading.Lock()
_JOBS: dict[str, "Job"] = {}


@dataclass
class Job:
    id: str
    kind: str
    engine: str
    state: str = "queued"  # queued | running | done | error
    result: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "job_id": self.id,
            "kind": self.kind,
            "engine": self.engine,
            "state": self.state,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def new_job(kind: str, engine: str) -> Job:
    job = Job(id=uuid.uuid4().hex, kind=kind, engine=engine)
    with _lock:
        _JOBS[job.id] = job
    return job


def get_job(job_id: str) -> Job | None:
    with _lock:
        return _JOBS.get(job_id)


def run_job(job_id: str, runner: Callable[[], dict[str, Any]]) -> None:
    """Execute ``runner`` and record its result/error on the job."""
    job = get_job(job_id)
    if job is None:
        return
    with _lock:
        job.state = "running"
        job.updated_at = time.time()
    try:
        result = runner()
        with _lock:
            job.result = result or {}
            job.state = "done"
            job.updated_at = time.time()
    except Exception as exc:  # noqa: BLE001 - record, never crash the thread
        with _lock:
            job.error = str(exc)
            job.state = "error"
            job.updated_at = time.time()


def reset() -> None:
    """Clear all jobs (tests)."""
    with _lock:
        _JOBS.clear()