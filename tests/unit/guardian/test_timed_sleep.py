"""Exercise the real guardian and persistent sleep contract with fake clocks."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from reachy_subconscious_expression_app.audio import mic_inject, night_volume
from reachy_subconscious_expression_app.behaviours import sleep_lock, timed_sleep
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_sleep_lock import _guardian, _join_fade, env  # noqa: F401


@pytest.fixture
def clock(env, monkeypatch):
    # Wall timestamps are UTC epoch seconds. The boottime clock includes suspend.
    value = ["first-boot", 400.0, 1_800_000_000.0]
    monkeypatch.setattr(timed_sleep, "_clock", lambda: tuple(value))
    (env / "night-volume.json").write_text('{"enabled": false}')
    return value


@pytest.mark.parametrize("seconds", [0, -1, True, 1.5, 86401])
def test_rejects_invalid_duration_without_creating_a_lock(clock, seconds):
    assert not timed_sleep.arm(seconds)
    assert not timed_sleep.is_armed()


def test_wall_clock_changes_do_not_move_same_boot_deadline(clock):
    assert timed_sleep.arm(60)
    clock[1] += 15
    clock[2] -= 3600
    assert timed_sleep.remaining_seconds() == 45
    clock[2] += 7200
    assert timed_sleep.remaining_seconds() == 45
    clock[1] += 45
    assert timed_sleep.reconcile(lambda: True)
    assert not timed_sleep.is_armed()


@pytest.mark.parametrize("elapsed,remaining", [(30, 30), (-3600, 60), (120, 0)])
def test_reboot_rebases_or_expires(clock, elapsed, remaining):
    assert timed_sleep.arm(60)
    clock[:] = ["second-boot", 5.0, clock[2] + elapsed]
    assert timed_sleep.remaining_seconds() == remaining
    assert timed_sleep.reconcile(lambda: True) is (remaining == 0)
    clock[2] += 3600
    assert timed_sleep.remaining_seconds() == (remaining or None)


def test_interrupted_replacement_preserves_previous_request(clock, monkeypatch):
    assert timed_sleep.arm(60)
    def fail_rename(*args):
        raise OSError("simulated interrupted rename")
    monkeypatch.setattr(live_contracts.os, "replace", fail_rename)
    assert not timed_sleep.arm(120)
    assert timed_sleep.remaining_seconds() == 60
    assert list(timed_sleep._path().parent.glob(".lc-*.tmp")) == []


def test_concurrent_writes_and_expiry_do_not_delete_a_replacement(clock):
    assert timed_sleep.arm(1)
    clock[1] += 1
    with ThreadPoolExecutor(2) as pool:
        expires = pool.submit(timed_sleep.reconcile, lambda: True)
        extends = pool.submit(timed_sleep.arm, 60)
        assert extends.result()
        expires.result()
    assert timed_sleep.remaining_seconds() == 60


def test_timed_sleep_blocks_ambient_wake_then_expires_without_waking(clock, env):
    g, _ = _guardian(env)
    g._handle_request_verb(live_contracts.VERB_SLEEP_FOR, arg="3600")
    _join_fade(g)
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_regular_locked()
    assert sleep_lock.is_locked()
    assert not g.wake(reason="wave")
    assert not g.noise_to_statue("noise")
    g._on_wake_event("okay_nabu", 0.9)
    assert g.state.current == State.SLEEPING
    clock[1] += 3600
    g._reconcile_timed_sleep()
    assert not sleep_lock.is_locked()
    assert g.state.current == State.SLEEPING
    assert g._spawned == []
    assert g._listener.is_armed()
    assert not live_contracts.read_guardian_state()["sleep_locked"]


def test_quiet_window_end_does_not_remove_timed_lock(clock, env):
    g, _ = _guardian(env, state=State.SLEEPING)
    assert timed_sleep.arm(60)
    assert sleep_lock.lock("schedule:window-start")
    g._reconcile_scheduled_sleep_lock()
    assert not sleep_lock.is_regular_locked()
    assert sleep_lock.is_locked()
    assert timed_sleep.remaining_seconds() == 60


def test_timed_expiry_during_quiet_window_keeps_sleep_locked(clock, env, monkeypatch):
    g, _ = _guardian(env, state=State.SLEEPING)
    assert timed_sleep.arm(60)
    monkeypatch.setattr(night_volume, "should_sleep_locked_now", lambda: True)
    clock[1] += 60
    g._reconcile_timed_sleep()
    assert not timed_sleep.is_armed()
    assert sleep_lock.is_regular_locked()
    assert g.state.current == State.SLEEPING
    assert g._spawned == []


def test_boot_after_deadline_stays_asleep_and_discards_only_timer(clock, env):
    assert timed_sleep.arm(60)
    clock[1] += 60
    g, _ = _guardian(env)
    assert g._apply_boot_sleep_lock()
    assert g.state.current == State.SLEEPING
    assert g._spawned == []
    assert not timed_sleep.is_armed()


def test_deliberate_unlock_clears_timer_without_waking(clock, env):
    g, _ = _guardian(env, state=State.SLEEPING)
    assert timed_sleep.arm(60)
    g._sleep_unlock()
    assert not timed_sleep.is_armed()
    assert g.state.current == State.SLEEPING


def test_invalid_verb_never_degrades_to_plain_sleep(clock, env):
    g, _ = _guardian(env)
    for arg in (None, "0", "86401", "30.5", "²", "9" * 5000):
        g._handle_request_verb(live_contracts.VERB_SLEEP_FOR, arg=arg)
    assert g.state.current == State.IDLE
    assert not sleep_lock.is_locked()


def test_sleep_for_reuses_guardian_teardown_and_retains_estop(clock, env, monkeypatch):
    from reachy_subconscious_expression_app.conversation import pipecat_client

    g, hook = _guardian(env)
    hook.start()
    g._guard_mode_active = True
    g._motor_estop.set()
    calls = []

    def stop_guard(reason):
        assert reason == "sleep"
        calls.append("guard")
        g._guard_mode_active = False

    def disable_torque(reason, **kwargs):
        assert reason == "sleep"
        calls.append("torque-off")

    monkeypatch.setattr(g, "_exit_guard_mode", stop_guard)
    monkeypatch.setattr(g, "_ensure_torque_off", disable_torque)
    monkeypatch.setattr(pipecat_client, "close_from_guardian", lambda: calls.append("pipecat"))
    monkeypatch.delenv(mic_inject.ENV_DIR, raising=False)
    monkeypatch.setattr(mic_inject, "_singleton", None)
    assert g._sleep_for(60)
    _join_fade(g)
    clock[1] += 60
    g._reconcile_timed_sleep()

    assert calls == ["guard", "pipecat", "torque-off"]
    assert not mic_inject.active()
    assert hook.events == ["start", "stop"]
    assert g._motor_estop.is_set()
    assert not g._listener.is_armed()
    assert g._spawned == []
    assert g.state.current == State.SLEEPING


def test_quiet_lock_write_failure_keeps_expired_lease(clock, env, monkeypatch):
    g, _ = _guardian(env, state=State.SLEEPING)
    assert timed_sleep.arm(60)
    monkeypatch.setattr(night_volume, "should_sleep_locked_now", lambda: True)
    monkeypatch.setattr(sleep_lock, "lock", lambda reason: False)
    clock[1] += 60
    g._reconcile_timed_sleep()
    assert timed_sleep.remaining_seconds() == 0
    assert sleep_lock.is_locked()


def test_corrupt_timer_remains_locked_until_deliberate_clear(clock):
    assert timed_sleep.arm(60)
    timed_sleep._path().write_text("{broken")
    assert timed_sleep.remaining_seconds() is None
    assert not timed_sleep.reconcile(lambda: True)
    assert sleep_lock.is_locked()
    assert timed_sleep.clear()


def test_refused_timed_sleep_clears_lease_if_guardian_is_still_awake(clock, env, monkeypatch):
    g, _ = _guardian(env)
    monkeypatch.setattr(g, "sleep", lambda **kwargs: False)
    assert not g._sleep_for(60)
    assert g.state.current == State.IDLE
    assert not sleep_lock.is_locked()


def test_expired_lease_does_not_quiet_lock_awake_guardian(clock, env, monkeypatch):
    g, _ = _guardian(env)
    assert timed_sleep.arm(60)
    monkeypatch.setattr(night_volume, "should_sleep_locked_now", lambda: True)
    clock[1] += 60
    g._reconcile_timed_sleep()
    assert g.state.current == State.IDLE
    assert not sleep_lock.is_locked()


def test_expiry_in_explicit_scope_does_not_create_a_permanent_lock(clock, env, monkeypatch):
    g, _ = _guardian(env, state=State.SLEEPING)
    assert timed_sleep.arm(60)
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "explicit")
    monkeypatch.setattr(night_volume, "should_sleep_locked_now", lambda: True)
    clock[1] += 60
    g._reconcile_timed_sleep()
    assert not sleep_lock.is_locked()
    assert g.state.current == State.SLEEPING
