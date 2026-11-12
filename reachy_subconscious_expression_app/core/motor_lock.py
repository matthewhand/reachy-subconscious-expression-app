"""Motor-control mutex — the safety layer after the 2026-05-16 incident.

Five layers, any one of which prevents two motor-owners from running
concurrently. Use as:

    from reachy_subconscious_expression_app.motor_lock import motor_lock

    with motor_lock(name="subconscious-body"):
        from reachy_mini import ReachyMini
        with ReachyMini() as r:
            ...

`with motor_lock(...)` will RAISE `MotorLockHeld` if another process is
already a motor-owner. Caller decides whether to retry or exit.

Layers implemented here:
  L2: fcntl.flock exclusive lock on /tmp/reachy-motor.lock
  L3: HTTP probe of the daemon's /api/daemon/robot-app-lock-status
  L5: heartbeat file with pid + name + started_at

Layers L1 (systemd Conflicts=) and L4 (single-broker pattern) live in
unit files + caller code respectively; this module enforces the
runtime contract.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import tempfile
import socket
import threading
import time
from pathlib import Path
from typing import Iterator

from .ephemeral_paths import path_for

log = logging.getLogger("motor_lock")


LOCK_FILE = path_for("motor_lock")
HEARTBEAT_FILE = path_for("motor_heartbeat")
HEARTBEAT_FRESH_S = 5.0  # peer is "fresh" if heartbeat < this old
HEARTBEAT_INTERVAL_S = 2.0
DAEMON_LOCK_URL = "http://localhost:8000/api/daemon/robot-app-lock-status"
DAEMON_PROBE_TIMEOUT_S = 1.5
# When True the daemon is required to report FREE; when False the daemon
# check is best-effort (we proceed if the daemon is unreachable). Default
# off because the daemon's lock is for *daemon-managed* apps and systemd
# services bypass it — so it'd always read FREE for us. But useful to flip
# on if the daemon ever surfaces our acquires.
REQUIRE_DAEMON_FREE = os.environ.get("REACHY_REQUIRE_DAEMON_FREE", "0") == "1"


class MotorLockHeld(RuntimeError):
    """Raised when another process is already a motor-owner."""


# ---------- L2: fcntl exclusive lock --------------------------------------

class _FileLock:
    """Process-level exclusive lock. Non-blocking; raises on contention."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fh = None

    def __enter__(self) -> "_FileLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = open(self.path, "w")
        try:
            fcntl.flock(self._fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self._fh.close()
            self._fh = None
            raise MotorLockHeld(
                f"Another process is already holding the motor lock at {self.path}. "
                f"Refuse to start to prevent motor conflict."
            )
        # Stamp the lock file with our identity for debugging.
        self._fh.write(json.dumps({
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "started_at": time.time(),
        }) + "\n")
        self._fh.flush()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._fh is not None:
            try:
                fcntl.flock(self._fh, fcntl.LOCK_UN)
            except Exception:
                pass
            self._fh.close()
            self._fh = None


# ---------- L3: daemon RobotAppLock probe ---------------------------------

def _check_daemon_free(expected_app: str | None = None) -> tuple[bool, str]:
    """Check for a free slot or the expected managed holder."""
    from http.client import HTTPException
    from urllib.error import HTTPError
    from urllib.request import urlopen

    try:
        with urlopen(DAEMON_LOCK_URL, timeout=DAEMON_PROBE_TIMEOUT_S) as response:
            payload = response.read(4097)
    except HTTPError as exc:
        if exc.code == 404 and expected_app is None and not REQUIRE_DAEMON_FREE:
            return True, "daemon does not expose the app lock API"
        return False, "daemon rejected the app lock status request"
    except (OSError, HTTPException):
        if REQUIRE_DAEMON_FREE or expected_app is not None:
            return False, "daemon app lock status is unreachable"
        return True, "daemon app lock status is unreachable"
    if len(payload) > 4096:
        return False, "daemon app lock response exceeds size limit"
    try:
        data = json.loads(payload)
    except (ValueError, RecursionError):
        return False, "daemon app lock response is invalid"
    if not isinstance(data, dict):
        return False, "daemon app lock response must be an object"
    state = data.get("state")
    holder = data.get("holder_name")
    if expected_app is not None:
        if state == "local_app" and holder == expected_app:
            return True, "daemon reserved this app's slot"
        return False, "daemon slot is not reserved for this app"
    if state == "free":
        return True, "daemon lock FREE"
    return False, "daemon lock is not free"


# ---------- L5: heartbeat -------------------------------------------------

def _pid_alive(pid: int) -> bool:
    """True if the given PID exists in the OS process table. Never raises."""
    try:
        os.kill(pid, 0)  # signal 0 = existence check only, sends nothing
        return True
    except ProcessLookupError:
        return False  # ESRCH: no such process
    except PermissionError:
        return True   # EPERM: process exists but we can't signal it (different uid)
    except OSError:
        return False  # pragma: no cover


def _read_peer_heartbeat() -> dict | None:
    if not HEARTBEAT_FILE.exists():
        return None
    try:
        data = json.loads(HEARTBEAT_FILE.read_text())
    except Exception:
        return None
    age = time.time() - float(data.get("ts", 0))
    if age > HEARTBEAT_FRESH_S:
        return None
    pid = data.get("pid")
    if pid == os.getpid():
        return None  # our own stale heartbeat from a previous lock; ignore
    # Even if the heartbeat is fresh, the peer may have crashed between its last
    # write and now. Verify the PID is actually alive before refusing.
    if pid is not None and not _pid_alive(int(pid)):
        return None
    return data


def _write_heartbeat(name: str) -> None:
    HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps({
        "pid": os.getpid(),
        "name": name,
        "started_at": time.time(),
        "ts": time.time(),
    })
    # Atomic write: a concurrent _read_peer_heartbeat() must never observe a
    # truncated JSON (write_text truncates-then-writes), which json.loads would
    # reject -> a LIVE peer silently treated as absent in the advisory L5 gate.
    # UNIQUE tmp per write (mkstemp): the heartbeat THREAD and an explicit
    # _write_heartbeat() call can race, and a shared tmp name would let one
    # writer's os.replace find the tmp already consumed by the other.
    fd, tmp = tempfile.mkstemp(dir=str(HEARTBEAT_FILE.parent),
                               prefix=".hb-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, HEARTBEAT_FILE)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _clear_heartbeat() -> None:
    try:
        if HEARTBEAT_FILE.exists():
            data = json.loads(HEARTBEAT_FILE.read_text())
            if data.get("pid") == os.getpid():
                HEARTBEAT_FILE.unlink()
    except Exception:
        pass


class _HeartbeatThread(threading.Thread):
    def __init__(self, name: str) -> None:
        super().__init__(name="motor-heartbeat", daemon=True)
        self._owner_name = name
        # Note: NOT `_stop` — that name collides with Thread's internal slot.
        self._stop_event = threading.Event()

    def run(self) -> None:
        while not self._stop_event.is_set():
            try:
                _write_heartbeat(self._owner_name)
            except Exception:
                log.exception("heartbeat write failed")
            self._stop_event.wait(HEARTBEAT_INTERVAL_S)

    def stop(self) -> None:
        self._stop_event.set()
        # Wait for the heartbeat loop to exit before clearing, so it can't
        # write a fresh heartbeat after we delete the file.
        self.join(timeout=HEARTBEAT_INTERVAL_S + 0.5)
        _clear_heartbeat()


# ---------- public API ----------------------------------------------------

@contextlib.contextmanager
def motor_lock(name: str, *, expected_app: str | None = None) -> Iterator[None]:
    """Acquire the motor mutex for the duration of the with-block.

    name: human-readable owner name for logs + heartbeat (e.g. "subconscious-body").
    expected_app: if set, require that app to hold the local daemon slot.
    Raises MotorLockHeld if any layer says no.
    """
    # L5: peer heartbeat check first (cheapest).
    peer = _read_peer_heartbeat()
    if peer is not None:
        raise MotorLockHeld(
            f"peer motor-owner is active: {peer}. Refusing to start."
        )

    # L3: daemon probe.
    ok, reason = _check_daemon_free(expected_app)
    if not ok:
        raise MotorLockHeld(f"daemon-side lock not free: {reason}")

    # L2: fcntl flock — the hard guarantee.
    # The try/finally wrapper around heartbeat ensures that if heartbeat
    # construction or .start() raises, the file_lock is still released
    # (previously this window leaked the lock fd).
    file_lock = _FileLock(LOCK_FILE)
    file_lock.__enter__()
    try:
        heartbeat = _HeartbeatThread(name)
        heartbeat.start()
        log.info("motor_lock acquired by %r (pid=%d)", name, os.getpid())
        try:
            yield
        finally:
            heartbeat.stop()
            log.info("motor_lock released by %r", name)
    finally:
        file_lock.__exit__(None, None, None)


# ---------- diagnostic ----------------------------------------------------

def status() -> dict:
    """Snapshot of who (if anyone) holds the lock. For WebUI + debugging."""
    peer = _read_peer_heartbeat()
    daemon_ok, daemon_reason = _check_daemon_free()
    return {
        "peer_heartbeat": peer,
        "daemon_lock_free": daemon_ok,
        "daemon_reason": daemon_reason,
        "lock_file": str(LOCK_FILE),
        "lock_file_present": LOCK_FILE.exists(),
    }
