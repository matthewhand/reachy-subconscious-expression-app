"""Issue #54 — subconscious torque bookkeeping (motor-state truth, Statue rest,
sticky e-stop on respawn, no double wake on a boot TimeoutError)."""

from __future__ import annotations

import os
import sys
import threading
import time
import types
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious import motor_state
from reachy_subconscious_expression_app.subconscious import service as svc_mod
from reachy_subconscious_expression_app.subconscious.service import SubconsciousService
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine


class FakeReachy:
    def __init__(self) -> None:
        self.calls: list = []
        self.gotos: list[dict] = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def enable_motors(self, ids=None):
        self.calls.append("enable")

    def disable_motors(self, ids=None):
        self.calls.append("disable" if ids is None else "disable_ids")

    def wake_up(self):
        self.calls.append("wake_up")

    def goto_sleep(self):
        self.calls.append("goto_sleep")

    def goto_target(self, *a, **k):
        self.calls.append("goto")
        self.gotos.append(dict(k))

    def play_move(self, *a, **k):
        self.calls.append("play_move")

    def set_target(self, *a, **k):
        self.calls.append("set_target")

    def get_current_joint_positions(self):
        return ([0.0] * 7, [0.0, 0.0])


@pytest.fixture
def env(monkeypatch, tmp_path):
    class _Null:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(svc_mod, "motor_lock", lambda name=None: _Null())
    monkeypatch.setattr(svc_mod, "_m51_auto_migrate", lambda: 0)
    monkeypatch.setattr(svc_mod, "drain_notifications_to_desires", lambda **kw: None)
    monkeypatch.setattr(svc_mod, "spawn_default_controller", lambda: None)
    monkeypatch.setattr(svc_mod, "MotorWatchdog", lambda r: MagicMock())
    monkeypatch.setattr(svc_mod, "spawn_default_subscriber", lambda: None)
    mod = types.ModuleType("reachy_mini")
    mod.ReachyMini = lambda: None
    mod.INIT_HEAD_POSE = "INIT"
    monkeypatch.setitem(sys.modules, "reachy_mini", mod)
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))
    monkeypatch.setenv("REACHY_STATUE_REST_S", "0")   # opt in per test
    return tmp_path


def _start(svc):
    th = threading.Thread(target=svc.run, daemon=True)
    th.start()
    return th


def _wait(pred, timeout=4.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def _svc(tmp_path, fake, **kw):
    return SubconsciousService(
        queue=DesiresQueue(path=tmp_path / "q.jsonl"),
        state_machine=StateMachine(initial=State.IDLE), reachy=fake, **kw)


def test_connect_publishes_energised_for_this_process(env):
    fake = FakeReachy()
    svc = _svc(env, fake)
    th = _start(svc)
    try:
        assert _wait(lambda: (motor_state.read_state(same_process=True) or {})
                     .get("motors_at_rest") is False)
        st = motor_state.read_state()
        assert st["pid"] == os.getpid()
    finally:
        svc.stop()
        th.join(3)


def test_sleep_teardown_publishes_rest(env):
    fake = FakeReachy()
    svc = _svc(env, fake)
    th = _start(svc)
    assert _wait(lambda: svc.motors_resting is False)
    svc.stop()
    th.join(3)
    assert "goto_sleep" in fake.calls and "disable" in fake.calls
    assert svc.rested_on_shutdown is True
    assert motor_state.read_state()["motors_at_rest"] is True


def test_paused_teardown_does_not_claim_rest(env):
    """Motor-paused teardown skips disable — it must not report rest either
    (the guardian's sleep() then torque-offs on the shared handle)."""
    fake = FakeReachy()
    paused = {"v": False}
    svc = _svc(env, fake, motor_paused_fn=lambda: paused["v"])
    th = _start(svc)
    assert _wait(lambda: svc.motors_resting is False)
    paused["v"] = True
    svc.stop()
    th.join(3)
    assert "disable" not in fake.calls
    assert svc.rested_on_shutdown is False


def test_spawn_under_guardian_estop_never_energises(env):
    fake = FakeReachy()
    svc = _svc(env, fake, estop_latched=True)
    th = _start(svc)
    try:
        assert _wait(lambda: "disable" in fake.calls)
        time.sleep(0.3)
        assert "enable" not in fake.calls
        # A request to energise is refused while latched.
        svc.request_energize()
        time.sleep(0.3)
        assert "enable" not in fake.calls
        assert motor_state.read_state()["motors_at_rest"] is True
    finally:
        svc.stop()
        th.join(3)


def test_statue_rest_torque_off_then_energise_keeps_body_yaw(env, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_REST_S", "0.3")
    fake = FakeReachy()
    svc = _svc(env, fake, statue_idle_fn=lambda: True)
    th = _start(svc)
    try:
        assert _wait(lambda: svc.motors_resting is True and svc.statue_rested)
        assert "disable" in fake.calls
        assert "goto_sleep" not in fake.calls          # torque_off in place
        assert motor_state.read_state()["motors_at_rest"] is True
        n_enable = fake.calls.count("enable")
        fake.gotos.clear()
        svc.request_energize()                          # a wave / wake
        assert _wait(lambda: svc.motors_resting is False)
        assert fake.calls.count("enable") == n_enable + 1
        # Upright from a Statue rest keeps the torso (no centre yank).
        assert fake.gotos and fake.gotos[-1].get("body_yaw", "MISSING") is None
        assert motor_state.read_state()["motors_at_rest"] is False
    finally:
        svc.stop()
        th.join(3)


def test_statue_rest_disabled_with_zero(env, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_REST_S", "0")
    fake = FakeReachy()
    svc = _svc(env, fake, statue_idle_fn=lambda: True)
    th = _start(svc)
    try:
        assert _wait(lambda: svc.motors_resting is False)
        time.sleep(0.6)
        assert "disable" not in fake.calls
    finally:
        svc.stop()
        th.join(3)


def test_statue_rest_not_outside_statue(env, monkeypatch):
    monkeypatch.setenv("REACHY_STATUE_REST_S", "0.2")
    fake = FakeReachy()
    svc = _svc(env, fake, statue_idle_fn=lambda: False)
    th = _start(svc)
    try:
        assert _wait(lambda: svc.motors_resting is False)
        time.sleep(0.6)
        assert "disable" not in fake.calls
    finally:
        svc.stop()
        th.join(3)


def test_statue_rest_mode_env(monkeypatch):
    monkeypatch.delenv("REACHY_STATUE_REST_MODE", raising=False)
    monkeypatch.delenv("REACHY_STATUE_REST_S", raising=False)
    assert svc_mod.statue_rest_mode() == "torque_off"
    assert svc_mod.statue_rest_s() == 30.0
    monkeypatch.setenv("REACHY_STATUE_REST_MODE", "sleep_pose")
    assert svc_mod.statue_rest_mode() == "sleep_pose"
    monkeypatch.setenv("REACHY_STATUE_REST_MODE", "bogus")
    assert svc_mod.statue_rest_mode() == "torque_off"
    monkeypatch.setenv("REACHY_STATUE_REST_S", "junk")
    assert svc_mod.statue_rest_s() == 30.0


def test_compliant_rest_falls_back_to_torque_off():
    fake = FakeReachy()

    def refuse():
        raise RuntimeError("Gravity compensation mode is only supported with Placo")

    fake.enable_gravity_compensation = refuse
    svc = SubconsciousService(queue=MagicMock())
    os.environ["REACHY_STATUE_REST_MODE"] = "compliant"
    try:
        assert svc._statue_rest(fake, 31.0) is True
    finally:
        del os.environ["REACHY_STATUE_REST_MODE"]
    assert "disable" in fake.calls and svc._compliant is False


def test_safe_wake_up_timeout_does_not_double_wake(monkeypatch):
    mod = types.ModuleType("reachy_mini")
    mod.INIT_HEAD_POSE = "INIT"
    monkeypatch.setitem(sys.modules, "reachy_mini", mod)
    fake = FakeReachy()

    def slow_goto(*a, **k):
        fake.calls.append("goto")
        raise TimeoutError("task not confirmed")

    fake.goto_target = slow_goto
    svc_mod._safe_wake_up(fake)
    # One home goto, no wake_up() fallback (its 2nd goto + roll emote was the
    # "violent" double wake). The antenna torque release may follow.
    assert fake.calls.count("goto") == 1
    assert "wake_up" not in fake.calls


def test_motor_state_staleness(env):
    motor_state.write_motor_wake()
    assert motor_state.read_state(same_process=True)["motors_at_rest"] is False
    st = motor_state.read_state()
    st["pid"] = os.getpid() + 999_999        # a previous guardian process
    motor_state._atomic_write(motor_state.state_file(), st)
    assert motor_state.read_state(same_process=True) is None
    assert motor_state.read_state() is not None      # WebUI reader unchanged
    assert motor_state.is_stale(st, same_process=False) is False
    st["boot_id"] = "another-boot"
    if motor_state._BOOT_ID is not None:
        assert motor_state.is_stale(st, same_process=False) is True
