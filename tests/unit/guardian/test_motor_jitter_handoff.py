"""Synthetic regression for motor ownership and small antenna target changes."""
import threading
from types import SimpleNamespace
from unittest.mock import Mock

from reachy_subconscious_expression_app.behaviours import antenna as ant
from reachy_subconscious_expression_app.guard import antennas as patrol
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.service import SubconsciousService


def test_paused_idle_does_not_cut_another_writers_torque(monkeypatch):
    release = Mock(return_value=True)
    monkeypatch.setattr(ant,"release_antennas",release)
    hold = ant.ChatAntennaHold()
    hold.held = hold.powered = True
    reachy = object()
    assert ant.tick_chat_antenna(hold, reachy, conversation_active=False,
                                 motors_at_rest=True, motor_paused=True) == ant.NONE
    assert hold.held and hold.powered
    release.assert_not_called()
    assert ant.tick_chat_antenna(hold, reachy, conversation_active=False,
                                 motors_at_rest=True) == ant.RELEASE
    release.assert_called_once_with(reachy)


def test_routine_writer_publishes_before_sampling_pause_and_releases():
    s = object.__new__(SubconsciousService)
    s._motor_busy_event = threading.Event()
    s._kill_motors = threading.Event()
    s._stop = threading.Event()
    s._estop_latched = False
    for pause in (False, True):
        def read_pause():
            assert s._motor_busy_event.is_set()
            return pause
        s._motor_paused_fn = read_pause
        with s._routine_motor_slot() as claimed:
            assert claimed == (not pause)
        assert not s._motor_busy_event.is_set()


def test_indicator_never_writes_after_refused_or_revoked_handoff(monkeypatch):
    from reachy_subconscious_expression_app.guardian import orchestrator as module
    move = Mock()
    monkeypatch.setattr(module.antenna_indicator, "apply_pose",move)
    target = [-3.05, .1745]
    for granted, resting, revoked in ((False,False,False),(True,True,False),(True,False,True)):
        g = object.__new__(Guardian)
        g._lifecycle_lock = threading.RLock()
        g._antenna_indicator_busy = False
        g._antenna_indicator_target = lambda: target
        g._antenna_indicator_blocked = lambda: revoked and g._antenna_indicator_busy
        g._indicator_mode = lambda: "statue_rest" if resting else "statue"
        g._daemon_motor_mode = lambda: module.daemon_motors.MODE_ENABLED
        g._wait_subconscious_motor_idle = lambda _: granted
        g._reachy = object()
        assert g._antenna_indicator_move(target) is False
        assert not g._antenna_indicator_busy
    move.assert_not_called()


def test_guard_small_decay_uses_last_sent_pose_and_lands(monkeypatch):
    gate = [True]
    monkeypatch.setattr(ant,"allow_writes",lambda: gate[0])
    sent = []
    motor = SimpleNamespace(set_target=lambda *,antennas: sent.append(tuple(antennas)))
    ctrl = patrol.GuardAntennaController()
    for i in range(67):
        ctrl._mic_angle = max(patrol.REST_ANGLE,patrol.MAX_ANGLE-i*.01)
        ctrl.apply(motor)
    print("guard decay was 51 writes; now",len(sent))
    assert 1 < len(sent) < 15
    assert sent[-1] == (-patrol.REST_ANGLE,patrol.REST_ANGLE)
    ctrl.reset(stow=True)
    gate[0] = False
    assert not ctrl.apply(motor)
    gate[0] = True
    assert ctrl.apply(motor)
    assert not ctrl.apply(motor)
    assert sent[-1] == (0.,0.)
