"""Regression tests for PR #477 motor-handoff contracts and guard-state clear."""
import threading
import time
from unittest.mock import Mock

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian


def _guard_with_motor_state():
    g = object.__new__(Guardian)
    g._lifecycle_lock = threading.RLock()
    g._guard_mode_active = False
    g._guard_motor_paused = False
    g._guard_thread = None
    g._guard_yaw_restore_pending = False
    g._guard_locked_on = False
    g._guard_tracked_label = None
    g._guard_body_yaw = None
    g._guard_yaw_extent = None
    g._wake_origin = None
    g._statue = False
    g._reachy = None
    g._stop = threading.Event()
    g._guard_stop = threading.Event()
    g._motor_estop = threading.Event()
    g._look_at_cancel = threading.Event()
    g._look_at_thread = None
    g._look_at_busy = False
    g._publish_guard_state = Mock()
    g._record_mode = Mock()
    g._set_automatic_body_yaw = Mock()
    return g


def test_publish_guard_state_false_clears_engaged_state_on_disk(tmp_path, monkeypatch):
    """_publish_guard_state(False) must explicitly clear on-disk guard_mode_engaged."""
    state_file = tmp_path / "guardian_state.json"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(state_file))

    g = _guard_with_motor_state()
    g.state = type("_S", (), {"current": type("_C", (), {"value": "IDLE"})()})()
    g._wake_word_armed = lambda: True
    g.person_absent_s = lambda: None
    # Restore the real _publish_guard_state method for this test.
    g._publish_guard_state = Guardian._publish_guard_state.__get__(g, Guardian)

    g._publish_guard_state(True)
    assert (live_contracts.read_guardian_state() or {}).get("guard_mode_engaged") is True

    g._publish_guard_state(False)
    assert (live_contracts.read_guardian_state() or {}).get("guard_mode_engaged") is False


def test_antenna_indicator_exception_fails_closed_and_recovers(monkeypatch):
    """allow_writes() error fails closed (blocked=True) and recovers next tick."""
    from reachy_subconscious_expression_app.behaviours import antenna as ant

    state = {"fail": True}

    def flaky():
        if state["fail"]:
            raise RuntimeError("transient read failure")
        return True

    monkeypatch.setattr(ant, "allow_writes", flaky)
    g = _guard_with_motor_state()
    g._reachy = object()

    assert g._antenna_indicator_blocked() is True
    state["fail"] = False
    assert g._antenna_indicator_blocked() is False


def test_cancel_look_at_clears_busy_when_exited_under_lifecycle_lock():
    """With _lifecycle_lock held, a cancelled look-at that exits clears _look_at_busy."""
    g = _guard_with_motor_state()
    g._look_at_busy = True
    started = threading.Event()

    def look_at_worker():
        started.set()
        g._look_at_cancel.wait(timeout=2.0)

    t = threading.Thread(target=look_at_worker, daemon=True)
    g._look_at_thread = t
    t.start()
    assert started.wait(timeout=1.0)

    with g._lifecycle_lock:
        g._cancel_look_at("guard", timeout_s=1.0)
        assert not t.is_alive()
        assert not g._look_at_cancel.is_set()
        assert g._look_at_busy is False


def test_cancel_look_at_preserves_busy_while_stuck_writer_alive():
    """If a look-at thread stays alive past join timeout, _look_at_busy remains True."""
    g = _guard_with_motor_state()
    g._look_at_busy = True
    release_stuck = threading.Event()
    started = threading.Event()

    def stuck_writer():
        started.set()
        try:
            release_stuck.wait(timeout=2.0)
        finally:
            g._look_at_busy = False

    t = threading.Thread(target=stuck_writer, daemon=True)
    g._look_at_thread = t
    t.start()
    assert started.wait(timeout=1.0)

    g._cancel_look_at("guard", timeout_s=0.05)
    assert t.is_alive()
    assert g._look_at_busy is True

    release_stuck.set()
    t.join(timeout=1.0)
    assert g._look_at_busy is False


def test_wait_subconscious_motor_idle_fails_closed_and_patrol_exits_on_stop(monkeypatch):
    """_wait_subconscious_motor_idle error fails closed and patrol exits cleanly on stop."""
    g = _guard_with_motor_state()
    reachy = Mock()
    g._reachy = reachy

    class RaisingEvent(threading.Event):
        def is_set(self):
            raise RuntimeError("transient state read failure")

    g._subconscious_motor_busy = RaisingEvent()
    assert g._wait_subconscious_motor_idle(0.0) is False

    from reachy_subconscious_expression_app.guardian import orchestrator as _orch

    monkeypatch.setattr(_orch, "_get_guard_detector", lambda: _orch._NullDetector())
    monkeypatch.setattr(_orch, "_guard_enter_motor_wait_s", lambda: 0.05)

    g._guard_mode_active = True
    t = threading.Thread(target=g._guard_patrol_loop, daemon=True)
    t.start()
    time.sleep(0.15)
    assert t.is_alive()
    reachy.set_automatic_body_yaw.assert_not_called()

    g._guard_mode_active = False
    g._guard_stop.set()
    t.join(timeout=1.5)
    assert not t.is_alive()
    assert g._guard_yaw_restore_pending is False
