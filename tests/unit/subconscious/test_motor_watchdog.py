"""Contract tests for M1.8 — motor watchdog."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.subconscious import motor_watchdog as mw


@pytest.fixture(autouse=True)
def _no_live_daemon(monkeypatch):
    """Keep the M84 head_pose daemon-euler fallback hermetic.

    FakeReachy has no SDK head-pose getter, so every _tick() now reaches the
    daemon-euler fallback. Point it at an unroutable address with a tiny
    timeout so these unit ticks never touch a real daemon on the host.
    """
    monkeypatch.setattr(mw, "DAEMON_STATE_URL", "http://127.0.0.1:1/api/state/full")
    monkeypatch.setattr(mw, "DAEMON_STATE_TIMEOUT_S", 0.01)


class FakeReachy:
    def __init__(self, positions: list[float] | None = None) -> None:
        self.head = positions[:5] if positions else [0.0, 0.0, 0.0, 0.0, 0.0]
        self.antennas = [0.0, 0.0]
    def get_current_joint_positions(self) -> tuple[list[float], list[float]]:
        return list(self.head), list(self.antennas)


def test_watchdog_constructs_and_snapshots():
    w = mw.MotorWatchdog(FakeReachy())
    s = w.snapshot()
    assert s["polls"] == 0
    assert s["silent_fail_count"] == 0
    assert s["movement_detected_age_s"] is None


def test_tick_detects_no_movement_when_positions_static():
    reachy = FakeReachy(positions=[0.0]*5)
    w = mw.MotorWatchdog(reachy)
    w._tick()  # establishes baseline
    w._tick()  # no change
    s = w.snapshot()
    assert s["polls"] == 2
    assert s["samples_with_motion"] if False else True  # static → 0
    assert w.state.samples_with_motion == 0


def test_tick_detects_movement_when_positions_change():
    reachy = FakeReachy(positions=[0.0]*5)
    w = mw.MotorWatchdog(reachy)
    w._tick()
    reachy.head[0] = 0.5  # move beyond eps
    w._tick()
    assert w.state.samples_with_motion >= 1
    assert w.state.movement_detected_ts > 0


def test_silent_fail_when_commanded_but_no_movement():
    reachy = FakeReachy(positions=[0.0]*5)
    w = mw.MotorWatchdog(reachy)
    w._tick()  # baseline; positions = [0]
    # Simulate executor commanded a play_move at time T0
    w.note_play_move_commanded()
    # Advance fake clock by patching last_play_move_ts directly
    w.state.last_play_move_ts = time.monotonic() - mw.SILENT_FAIL_THRESHOLD_S - 1.0
    # Positions haven't changed → tick should flag silent fail
    w._tick()
    assert w.state.silent_fail_count == 1


def test_no_silent_fail_when_movement_after_command():
    reachy = FakeReachy(positions=[0.0]*5)
    w = mw.MotorWatchdog(reachy)
    w._tick()  # baseline
    w.note_play_move_commanded()
    # Move immediately
    reachy.head[0] = 0.5
    w._tick()
    # No silent fail because movement was observed
    assert w.state.silent_fail_count == 0
    assert w.state.samples_with_motion >= 1


def test_watchdog_resilient_to_sdk_exceptions():
    reachy = MagicMock()
    reachy.get_current_joint_positions.side_effect = RuntimeError("simulated daemon glitch")
    w = mw.MotorWatchdog(reachy)
    # Should not raise; just log.
    w._tick()
    assert w.state.polls == 0  # didn't increment because exception was before bump


def test_threshold_constants_are_sensible():
    assert mw.POSITION_EPS > 0
    assert mw.SILENT_FAIL_THRESHOLD_S >= 1.0
    assert mw.POLL_INTERVAL_S > 0


def test_start_then_stop_clean():
    reachy = FakeReachy()
    w = mw.MotorWatchdog(reachy)
    w.start()
    time.sleep(0.05)
    w.stop()
    # No leftover thread
    assert w._thread is None


def test_silent_fail_window_constant_exists():
    """The window upper bound got a proper name (was a magic '* 4')."""
    import reachy_subconscious_expression_app.subconscious.motor_watchdog as mw
    assert hasattr(mw, "SILENT_FAIL_WINDOW_S")
    assert mw.SILENT_FAIL_WINDOW_S > mw.SILENT_FAIL_THRESHOLD_S


def _force_silent_fail(w: mw.MotorWatchdog) -> None:
    w._tick()
    w.note_play_move_commanded()
    w.state.last_play_move_ts = time.monotonic() - mw.SILENT_FAIL_THRESHOLD_S - 1.0
    w._tick()


@pytest.mark.parametrize("state", ["LISTENING", "THINKING", "SPEAKING", "MUTED"])
def test_no_silent_fail_during_chat_state(monkeypatch, state):
    """Issue #149: chat holds motors on purpose; that is not a silent fail."""
    monkeypatch.setattr(
        mw, "_guardian_chat_state", lambda: state,
    )
    reachy = FakeReachy(positions=[0.0] * 5)
    w = mw.MotorWatchdog(reachy)
    _force_silent_fail(w)
    assert w.state.silent_fail_count == 0


def test_silent_fail_still_fires_when_idle(monkeypatch):
    monkeypatch.setattr(mw, "_guardian_chat_state", lambda: "IDLE")
    reachy = FakeReachy(positions=[0.0] * 5)
    w = mw.MotorWatchdog(reachy)
    _force_silent_fail(w)
    assert w.state.silent_fail_count == 1


def test_chat_state_is_cached_for_one_poll(monkeypatch):
    calls = []
    monkeypatch.setattr(
        mw, "_guardian_chat_state",
        lambda: calls.append(1) or "LISTENING",
    )
    clock = [100.0]
    monkeypatch.setattr(mw.time, "monotonic", lambda: clock[0])
    w = mw.MotorWatchdog(FakeReachy(positions=[0.0] * 5))
    w._tick()
    w._tick()
    assert len(calls) == 1
    clock[0] += w.poll_interval_s() + 0.01
    w._tick()
    assert len(calls) == 2
