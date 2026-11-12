"""Persistent deadline for operator-requested timed sleep."""
from __future__ import annotations

import json
import logging
import math
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path

from ..core import live_contracts
from ..core.state_paths import persistent_path

MAX_DURATION_S = 86_400
log = logging.getLogger(__name__)


def _path() -> Path:
    return persistent_path("REACHY_TIMED_SLEEP_FILE", "timed-sleep.json")


def parse_duration(raw: str | None) -> int | None:
    if not raw or len(raw) > len(str(MAX_DURATION_S)):
        return None
    if not raw.isascii() or not raw.isdecimal():
        return None
    seconds = int(raw)
    return seconds if 1 <= seconds <= MAX_DURATION_S else None


@lru_cache(maxsize=1)
def _boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def _clock() -> tuple[str | None, float, float]:
    # Linux boottime includes time suspended. Boot identity keeps monotonic
    # deadlines valid across process restarts without mixing distinct boots.
    boottime = getattr(time, "CLOCK_BOOTTIME", None)
    elapsed = time.clock_gettime(boottime) if boottime is not None else time.monotonic()
    return _boot_id(), elapsed, time.time()


@dataclass(frozen=True)
class _Lease:
    boot_id: str | None
    elapsed_deadline: float
    wall_deadline: float
    max_remaining: float

    def remaining(self, boot_id: str | None, elapsed: float, wall: float) -> float:
        if boot_id is not None and boot_id == self.boot_id:
            delta = self.elapsed_deadline - elapsed
        else:
            delta = self.wall_deadline - wall
        return max(0.0, min(self.max_remaining, delta))


def _read(path: Path) -> _Lease | None:
    try:
        with path.open(encoding="utf-8") as file:
            raw = file.read(4097)
        if len(raw) > 4096:
            return None
        record = _Lease(**json.loads(raw))
        if record.boot_id is not None and not isinstance(record.boot_id, str):
            return None
        for value in (record.elapsed_deadline, record.wall_deadline, record.max_remaining):
            if type(value) not in (float, int) or not math.isfinite(value):
                return None
        return record if 0 < record.max_remaining <= MAX_DURATION_S else None
    except (OSError, TypeError, ValueError, OverflowError, RecursionError):
        return None


def is_armed() -> bool:
    """Presence keeps wake triggers blocked until the guardian clears it."""
    try:
        return _path().exists()
    except OSError:
        return False


def remaining_seconds() -> int | None:
    record = _read(_path())
    return math.ceil(record.remaining(*_clock())) if record is not None else None


def _write(path: Path, lease: _Lease) -> bool:
    return live_contracts._atomic_write_text(path, json.dumps(asdict(lease)) + "\n")


def arm(seconds: int) -> bool:
    if type(seconds) is not int or not 1 <= seconds <= MAX_DURATION_S:
        return False
    path = _path()
    try:
        with live_contracts._flock_ctx(path):
            boot, elapsed, wall = _clock()
            return _write(path, _Lease(boot, elapsed + seconds, wall + seconds, seconds))
    except OSError:
        log.warning("could not persist the timed sleep request", exc_info=True)
        return False


def reconcile(before_expiry: Callable[[], bool]) -> bool:
    """Rebase a surviving lease or remove it once due. Returns true on removal."""
    path = _path()
    try:
        with live_contracts._flock_ctx(path):
            lease = _read(path)
            if lease is None:
                # A malformed file stays locked until deliberate intervention.
                return False
            boot, elapsed, wall = _clock()
            remaining = lease.remaining(boot, elapsed, wall)
            if remaining <= 0:
                if not before_expiry():
                    return False
                path.unlink()
                return True
            if boot is not None and boot != lease.boot_id:
                _write(path, _Lease(boot, elapsed + remaining, lease.wall_deadline, remaining))
    except OSError:
        log.warning("could not reconcile the timed sleep request", exc_info=True)
    return False


def clear() -> bool:
    """Clear a timed lease on deliberate wake or unlock."""
    path = _path()
    try:
        if path.exists():
            with live_contracts._flock_ctx(path):
                path.unlink()
                return True
    except FileNotFoundError:
        pass
    except OSError:
        log.warning("could not clear the timed sleep request", exc_info=True)
    return False
