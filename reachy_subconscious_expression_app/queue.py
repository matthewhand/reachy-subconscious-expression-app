"""Append-only JSON-line desires queue.

Used by conscious-thread tools (writers) and the subconscious thread (reader).
For M5 we use a file at /tmp/reachy-desires.jsonl so the two halves of the
system can run as completely independent processes during bring-up.

Later milestones (M6+) keep the file as a debugging artifact and add an
in-memory queue as the hot path; the file becomes a write-through log.

Cross-process concurrency (M72)
-------------------------------
The queue file is written by **multiple independent OS processes** (the
transcript bridge, the MCP server, the WebUI, the narrator,
``bin/milestone_announce.py``, the in-process guardian, and the notification
drainer) and read/drained by the single subconscious process. The original
implementation did a bare ``open(path, "a")`` append in ``enqueue()`` and a
``readlines()``-then-``write_text("")`` truncate in ``drain()`` with no
serialisation, so a writer's append could land *between* the drainer's read
and its truncate and be silently dropped, and concurrent large appends could
leave a reader observing a torn JSON line.

M72 closes that race with an ``fcntl.flock(LOCK_EX)`` advisory lock on a
sidecar ``<path>.lock`` file (a sidecar so the lock fd survives the truncate
of the data file). ``enqueue``, ``drain`` and ``clear`` all hold the lock for
the whole of their read/append/truncate, making them mutually exclusive
across processes:

  - ``drain()`` holds the lock across read-then-truncate, so no append can
    interleave to be lost or to create a torn line.
  - ``enqueue()`` holds the lock across the append + flush, and the data is
    flushed before the lock is released, so any process that acquires the
    lock afterwards sees the complete line.

On a platform without ``fcntl`` (i.e. not Linux) the lock degrades to the
old bare behaviour with a one-time WARN. This app only runs on Linux/Pi and
the tests run on Linux, so the lock path is the only one exercised in
practice.
"""

from __future__ import annotations

import json
import logging
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .schema import MotionDesire

log = logging.getLogger("queue")

try:
    import fcntl
except ImportError:  # pragma: no cover - non-Linux only
    fcntl = None  # type: ignore[assignment]

# Emit the "no fcntl" warning at most once per process, not once per call.
_warned_no_fcntl = False


DEFAULT_PATH = Path(
    os.environ.get("REACHY_DESIRES_PATH", "/tmp/reachy-desires.jsonl")
)


@dataclass
class DesiresQueue:
    """File-backed FIFO, safe across processes.

    Writers append (``enqueue``); the subconscious reader drains
    (``drain``). All mutating operations serialise on a sidecar ``flock`` so
    concurrent processes cannot lose or tear writes — see the module
    docstring for the M72 concurrency contract.
    """

    path: Path = DEFAULT_PATH

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---- cross-process lock ----------------------------------------------

    @property
    def _lock_path(self) -> Path:
        """Sidecar lock file. Kept separate from the data file so the lock
        fd survives the data file's truncate in drain()/clear()."""
        return self.path.with_suffix(self.path.suffix + ".lock")

    @contextmanager
    def _locked(self) -> Iterator[None]:
        """Hold an exclusive cross-process lock for the with-block.

        Uses a blocking ``fcntl.flock(LOCK_EX)`` on the sidecar lock file so
        enqueue / drain / clear are mutually exclusive across processes. If
        ``fcntl`` is unavailable (non-Linux) this degrades to a no-op lock
        with a one-time warning, preserving the old bare behaviour.
        """
        global _warned_no_fcntl
        if fcntl is None:  # pragma: no cover - non-Linux only
            if not _warned_no_fcntl:
                log.warning(
                    "fcntl unavailable on this platform; desires queue runs "
                    "WITHOUT cross-process locking (writes may be lost under "
                    "concurrency). This app is only supported on Linux."
                )
                _warned_no_fcntl = True
            yield
            return

        self.path.parent.mkdir(parents=True, exist_ok=True)
        # "a" never truncates and creates on demand; we only need a stable fd
        # to lock against, not its contents.
        with open(self._lock_path, "a") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_fh, fcntl.LOCK_UN)

    # ---- writer side -----------------------------------------------------

    def enqueue(self, desire: MotionDesire) -> dict:
        """Append the desire as one JSON line. Returns a tiny ack dict.

        The append + flush happen while holding the cross-process lock, and
        the data is flushed before the lock is released, so any process that
        drains afterwards sees the whole line — never a torn one.
        """
        line = desire.model_dump_json()
        with self._locked():
            with self.path.open("a") as f:
                f.write(line + "\n")
                f.flush()
            depth = self._approx_depth()
        log.info("enqueue %s intent=%s source=%s depth~%d",
                 desire.id, desire.intent, desire.source, depth)
        return {"queued": True, "desire_id": str(desire.id), "queue_depth": depth}

    def _approx_depth(self) -> int:
        """Approximate queue depth = lines in file. O(n); fine for diagnostics.

        Callers that need this to be race-free relative to other writers must
        hold ``_locked()`` (``enqueue`` does); the public ``depth()`` takes
        the lock itself.
        """
        if not self.path.exists():
            return 0
        with self.path.open() as f:
            return sum(1 for _ in f)

    def depth(self) -> int:
        """Public, read-only queue depth. Used by the notification drainer
        (M20.6) for backpressure decisions: when the subconscious is already
        backed up with desires, the drainer skips this tick instead of
        piling more on. O(n) but n is tiny in practice.

        Takes the cross-process lock so the count is a consistent snapshot
        (no torn line from an in-flight append is counted)."""
        with self._locked():
            return self._approx_depth()

    def clear(self) -> None:
        """Truncate the queue. Tests and startup use this.

        Holds the cross-process lock so it cannot race a concurrent enqueue
        or drain (which would otherwise lose or duplicate a line)."""
        with self._locked():
            self.path.write_text("")

    # ---- reader side (used by subconscious in M6) ------------------------

    def drain(self) -> list[MotionDesire]:
        """Pop everything currently in the file. Atomic across processes.

        The read and the truncate happen under a single held cross-process
        lock (``_locked()``), so no concurrent ``enqueue`` can land between
        them — every appended desire is either fully drained here or appended
        after the truncate and drained next tick. Nothing is lost or doubled.

        Torn lines cannot be produced by cooperating processes any more (they
        all serialise on the lock), but the per-line ``try/except`` is kept so
        a pre-existing malformed line (e.g. from a crash mid-write before the
        lock existed) is skipped gracefully rather than aborting the drain.
        """
        with self._locked():
            if not self.path.exists():
                return []
            with self.path.open() as f:
                lines = f.readlines()
            if not lines:
                return []
            self.path.write_text("")
        out: list[MotionDesire] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(MotionDesire.model_validate_json(line))
            except Exception as e:
                log.warning("drain: malformed desire line dropped: %s (%r)", e, line[:80])
        return out

    def tail(self, n: int = 10) -> list[MotionDesire]:
        """Read-only peek at the most recent N desires. Used by /signals.

        Takes the lock so it reads a consistent snapshot rather than a file
        being concurrently truncated by drain()."""
        with self._locked():
            if not self.path.exists():
                return []
            with self.path.open() as f:
                lines = f.readlines()[-n:]
        out: list[MotionDesire] = []
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(MotionDesire.model_validate_json(line))
            except Exception:
                continue
        return out
