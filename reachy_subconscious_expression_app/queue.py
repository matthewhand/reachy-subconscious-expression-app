"""Append-only JSON-line desires queue.

Used by conscious-thread tools (writers) and the subconscious thread (reader).
For M5 we use a file at /tmp/reachy-desires.jsonl so the two halves of the
system can run as completely independent processes during bring-up.

Later milestones (M6+) keep the file as a debugging artifact and add an
in-memory queue as the hot path; the file becomes a write-through log.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator

from .schema import MotionDesire

log = logging.getLogger("queue")


DEFAULT_PATH = Path(
    os.environ.get("REACHY_DESIRES_PATH", "/tmp/reachy-desires.jsonl")
)


@dataclass
class DesiresQueue:
    """Process-local file-backed FIFO. Writers append; readers tail."""

    path: Path = DEFAULT_PATH

    def __post_init__(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)

    # ---- writer side -----------------------------------------------------

    def enqueue(self, desire: MotionDesire) -> dict:
        """Append the desire as one JSON line. Returns a tiny ack dict."""
        line = desire.model_dump_json()
        with self.path.open("a") as f:
            f.write(line + "\n")
        depth = self._approx_depth()
        log.info("enqueue %s intent=%s source=%s depth~%d",
                 desire.id, desire.intent, desire.source, depth)
        return {"queued": True, "desire_id": str(desire.id), "queue_depth": depth}

    def _approx_depth(self) -> int:
        """Approximate queue depth = lines in file. O(n); fine for diagnostics."""
        if not self.path.exists():
            return 0
        with self.path.open() as f:
            return sum(1 for _ in f)

    def depth(self) -> int:
        """Public, read-only queue depth. Used by the notification drainer
        (M20.6) for backpressure decisions: when the subconscious is already
        backed up with desires, the drainer skips this tick instead of
        piling more on. O(n) but n is tiny in practice."""
        return self._approx_depth()

    def clear(self) -> None:
        """Truncate the queue. Tests and startup use this."""
        self.path.write_text("")

    # ---- reader side (used by subconscious in M6) ------------------------

    def drain(self) -> list[MotionDesire]:
        """Pop everything currently in the file. Atomic-ish via truncate-after-read.

        Race: concurrent enqueues during this method may be lost or doubled
        depending on filesystem timing. For M5-M6 we accept this; the M6
        subconscious adds a true in-memory queue as the hot path.
        """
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
        """Read-only peek at the most recent N desires. Used by /signals."""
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
