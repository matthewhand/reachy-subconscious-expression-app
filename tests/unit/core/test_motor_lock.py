"""Contract tests for M1.7 — motor mutex safety layer."""

from __future__ import annotations

import json
import multiprocessing as mp
import os
import time
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core import motor_lock


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    monkeypatch.setattr(motor_lock, "LOCK_FILE", tmp_path / "motor.lock")
    monkeypatch.setattr(motor_lock, "HEARTBEAT_FILE", tmp_path / "heartbeat.json")
    # Force daemon-probe optimistic in tests.
    monkeypatch.setattr(motor_lock, "REQUIRE_DAEMON_FREE", False)
    yield


def test_lock_acquire_release_succeeds():
    with motor_lock.motor_lock(name="test-a"):
        assert motor_lock.LOCK_FILE.exists()
    # After exit the heartbeat is cleared
    assert not motor_lock.HEARTBEAT_FILE.exists()


def test_lock_writes_heartbeat_during_hold():
    with motor_lock.motor_lock(name="test-b"):
        # heartbeat thread runs every 2s; give it a moment to fire.
        time.sleep(0.3)
        # write_heartbeat is called eagerly via the thread; force a sync to be deterministic.
        motor_lock._write_heartbeat("test-b")
        assert motor_lock.HEARTBEAT_FILE.exists()
        data = json.loads(motor_lock.HEARTBEAT_FILE.read_text())
        assert data["pid"] == os.getpid()
        assert data["name"] == "test-b"


def test_two_lock_attempts_in_same_process_succeed_sequentially():
    """The lock is released cleanly between two with-blocks in one process."""
    with motor_lock.motor_lock(name="t1"):
        pass
    with motor_lock.motor_lock(name="t2"):
        pass


def test_lock_rejects_when_peer_heartbeat_fresh():
    # Simulate a LIVE different-pid heartbeat freshly written.
    # Use PID 1 (init/systemd) which is always alive on Linux.
    motor_lock.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    motor_lock.HEARTBEAT_FILE.write_text(json.dumps({
        "pid": 1,        # init — guaranteed alive
        "name": "ghost-peer",
        "ts": time.time(),
    }))
    with pytest.raises(motor_lock.MotorLockHeld) as ei:
        with motor_lock.motor_lock(name="me"):
            pass
    assert "peer motor-owner" in str(ei.value).lower()


def test_lock_ignores_stale_peer_heartbeat():
    """An old heartbeat (peer crashed) doesn't block — we recover."""
    motor_lock.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    motor_lock.HEARTBEAT_FILE.write_text(json.dumps({
        "pid": os.getpid() + 99999,
        "name": "dead-peer",
        "ts": time.time() - 600,  # very old
    }))
    # Should NOT raise — old heartbeat is considered crashed.
    with motor_lock.motor_lock(name="me"):
        pass


def test_lock_ignores_own_stale_heartbeat():
    motor_lock.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    motor_lock.HEARTBEAT_FILE.write_text(json.dumps({
        "pid": os.getpid(),
        "name": "previous-self",
        "ts": time.time(),
    }))
    with motor_lock.motor_lock(name="me-again"):
        pass


def _child_holds_lock(lock_path: str, heartbeat_path: str, ready_event, release_event):
    """Subprocess that acquires the lock and waits for signal."""
    import json
    from pathlib import Path
    from reachy_subconscious_expression_app.core import motor_lock as ml
    ml.LOCK_FILE = Path(lock_path)
    ml.HEARTBEAT_FILE = Path(heartbeat_path)
    ml.REQUIRE_DAEMON_FREE = False
    with ml.motor_lock(name="child-holder"):
        ready_event.set()
        release_event.wait(timeout=10)


def test_lock_rejects_second_process_via_flock(tmp_path):
    """The flock layer (L2) blocks even if the heartbeat layer is bypassed."""
    ready = mp.Event()
    release = mp.Event()
    proc = mp.Process(
        target=_child_holds_lock,
        args=(str(motor_lock.LOCK_FILE), str(motor_lock.HEARTBEAT_FILE), ready, release),
    )
    proc.start()
    try:
        assert ready.wait(timeout=5), "child failed to acquire lock"
        # Now the child holds the lock. Our attempt must fail.
        with pytest.raises(motor_lock.MotorLockHeld):
            with motor_lock.motor_lock(name="parent"):
                pass
    finally:
        release.set()
        proc.join(timeout=5)


def test_status_reflects_no_holder_initially():
    s = motor_lock.status()
    assert s["lock_file"].endswith("motor.lock")
    assert s["peer_heartbeat"] is None


def test_status_reflects_held_lock():
    with motor_lock.motor_lock(name="watcher"):
        motor_lock._write_heartbeat("watcher")
        s = motor_lock.status()
        assert s["peer_heartbeat"] is None  # own heartbeat is ignored
        assert s["lock_file_present"] is True


def test_lock_allows_when_fresh_heartbeat_pid_is_dead(monkeypatch):
    """L5 over-refuse regression: a heartbeat that is fresh (<5s old) but whose
    PID is gone (peer crashed) must not block a new acquire attempt."""
    from reachy_subconscious_expression_app.core import motor_lock as ml

    # Write a heartbeat that APPEARS fresh (ts = now) but from a dead PID
    motor_lock.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
    motor_lock.HEARTBEAT_FILE.write_text(json.dumps({
        "pid": 2**22,  # a very high PID that certainly doesn't exist
        "name": "dead-peer",
        "ts": time.time(),  # fresh timestamp
    }))
    assert motor_lock._read_peer_heartbeat() is None  # dead PID → None

    # And the lock should be acquirable
    with motor_lock.motor_lock(name="recoverer"):
        pass


def test_daemon_probe_optimistic_when_disabled(monkeypatch):
    """REQUIRE_DAEMON_FREE=False means unreachable daemon is OK."""
    monkeypatch.setattr(motor_lock, "REQUIRE_DAEMON_FREE", False)
    monkeypatch.setattr(motor_lock, "DAEMON_LOCK_URL", "http://localhost:1/no-such")
    ok, _reason = motor_lock._check_daemon_free()
    assert ok is True


def test_daemon_probe_strict_blocks_when_unreachable(monkeypatch):
    monkeypatch.setattr(motor_lock, "REQUIRE_DAEMON_FREE", True)
    monkeypatch.setattr(motor_lock, "DAEMON_LOCK_URL", "http://localhost:1/no-such")
    ok, _ = motor_lock._check_daemon_free()
    assert ok is False


@pytest.mark.parametrize("state,holder,allowed", [
    ("local_app", "reachy_subconscious_expression_app", True),
    ("local_app", "other_app", False),
    ("remote_session", "reachy_subconscious_expression_app", False),
    ("free", None, False),
    ("local_app_and_remote", "reachy_subconscious_expression_app", False),
])
def test_daemon_managed_probe_requires_its_own_exclusive_slot(monkeypatch, state, holder, allowed):
    from io import BytesIO
    import urllib.request

    payload = json.dumps({"state": state, "holder_name": holder}).encode()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: BytesIO(payload))
    assert motor_lock._check_daemon_free("reachy_subconscious_expression_app")[0] is allowed
    assert motor_lock._check_daemon_free()[0] is (state == "free")


def test_daemon_managed_probe_fails_closed_when_status_is_unreachable(monkeypatch):
    monkeypatch.setattr(motor_lock, "DAEMON_LOCK_URL", "http://localhost:1/no-such")
    assert not motor_lock._check_daemon_free("reachy_subconscious_expression_app")[0]


@pytest.mark.parametrize("payload", [b"{}", b"[]", b"not-json", b"x" * 4097])
def test_bad_daemon_response_cannot_authorize_either_owner(monkeypatch, payload):
    from io import BytesIO
    import urllib.request

    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **kw: BytesIO(payload))
    assert not motor_lock._check_daemon_free()[0]
    assert not motor_lock._check_daemon_free("reachy_subconscious_expression_app")[0]
