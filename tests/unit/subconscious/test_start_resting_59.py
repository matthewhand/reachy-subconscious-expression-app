"""Issue #59 — SubconsciousService(start_resting=True): a rested boot never
energises (no enable_motors / wake_up / goto_sleep) and publishes rest; the
flag is one-shot; the e-stop path still wins."""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.subconscious import motor_state
from reachy_subconscious_expression_app.subconscious import service as _svc
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


@pytest.fixture
def run_env(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "ms.json"))
    try:
        import reachy_mini  # noqa: F401
    except ImportError:                       # dev box without the SDK
        fake = types.ModuleType("reachy_mini")
        fake.ReachyMini = MagicMock(name="ReachyMini")
        monkeypatch.setitem(sys.modules, "reachy_mini", fake)
    monkeypatch.setattr(_svc, "MotorWatchdog", MagicMock())
    monkeypatch.setattr(_svc, "spawn_default_controller", MagicMock())
    monkeypatch.setattr(_svc.power_mod, "PowerController", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "AntennaListener", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "gate_reachy", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "release_antennas", MagicMock())
    return tmp_path


def _run(**kw):
    reachy = MagicMock(name="reachy")
    svc = _svc.SubconsciousService(
        queue=MagicMock(), state_machine=StateMachine(initial=State.IDLE),
        reachy=reachy, **kw)
    svc._stop.set()                           # skip the drain loop
    assert svc.run() == 0
    return svc, reachy


def test_start_resting_never_energises_and_publishes_rest(run_env):
    svc, reachy = _run(start_resting=True)
    reachy.enable_motors.assert_not_called()
    reachy.wake_up.assert_not_called()
    reachy.goto_sleep.assert_not_called()
    assert svc.motors_resting is True
    assert svc.statue_rested is True
    assert svc.rested_on_shutdown is True     # sleep() teardown won't animate
    assert motor_state.read_state()["motors_at_rest"] is True
    assert svc._start_resting is False        # one-shot


def test_default_start_still_energises(run_env):
    _svc_, reachy = _run()
    reachy.enable_motors.assert_called()


def test_estop_beats_start_resting(run_env):
    svc, reachy = _run(start_resting=True, estop_latched=True)
    reachy.enable_motors.assert_not_called()
    reachy.wake_up.assert_not_called()
    assert reachy.disable_motors.called      # e-stop path torque-offs
    assert svc._estop_latched is True
