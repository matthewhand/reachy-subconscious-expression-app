"""Issue #89 — on-request motors-off Statue (Sleep -> Statue rest).

Reuses the ``noise_to_statue`` path: torque never enabled, no chat, no
volume restore. Refused under sleep lock / e-stop. Existing ``wake:statue``
still energises the motors.
"""
from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_noise_to_statue_63 import (  # noqa: F401
    _asleep,
    _guardian,
    env,
)
from tests.unit.guardian.test_unlocked_boot_59 import _RestingSvc


@pytest.fixture(autouse=True)
def _no_quiet_window(env):
    """Unlocked voice sleep: no scheduled sleep lock."""
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    return env


def _enable_lock(monkeypatch):
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "on")


def test_statue_rest_from_unlocked_sleep_never_enables_torque(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    ok, why = g.request_statue_rest("test")
    assert ok is True and why == "ok"
    assert g.state.current == State.IDLE and g._statue and g._wait_in_statue
    assert spawns == [True]                    # subconscious starts RESTING
    assert "VOLUME" not in spawns              # no volume restore / audio
    assert "start" not in hook.events          # no chat
    assert g.queue.depth() == 0
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert r.mode == "disabled"
    assert g._wake_word_allowed()


def test_statue_rest_verb_reuses_noise_to_statue_path(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    g._handle_request_verb(live_contracts.VERB_STATUE_REST, "webui")
    assert g.state.current == State.IDLE and g._statue and g._wait_in_statue
    assert spawns == [True]
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert "start" not in hook.events


def test_wake_statue_rest_alias_also_keeps_torque_off(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    g._handle_request_verb(live_contracts.VERB_WAKE, "webui", arg="statue_rest")
    assert g._statue and g._wait_in_statue
    assert spawns == [True]
    assert "enable_motors" not in r.calls and "wake_up" not in r.calls
    assert "VOLUME" not in spawns


def test_statue_rest_refused_under_sleep_lock(env, monkeypatch):
    _enable_lock(monkeypatch)
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    assert sleep_lock.lock(reason="test")
    assert sleep_lock.is_locked()
    ok, why = g.request_statue_rest("test")
    assert ok is False and why == "sleep_locked"
    assert g.state.current == State.SLEEPING
    assert not g._statue
    assert spawns == []
    assert "enable_motors" not in r.calls
    g._handle_request_verb(live_contracts.VERB_STATUE_REST, "webui")
    assert g.state.current == State.SLEEPING and sleep_lock.is_locked()
    assert not g._statue


def test_statue_rest_refused_under_estop(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    estop_latch.latch(reason="test")
    g._motor_estop.set()
    ok, why = g.request_statue_rest("test")
    assert ok is False and why == "estopped"
    assert g.state.current == State.SLEEPING
    assert not g._statue
    assert spawns == []
    assert "enable_motors" not in r.calls
    g._handle_request_verb(live_contracts.VERB_STATUE_REST, "webui")
    assert g.state.current == State.SLEEPING and not g._statue


def test_wake_statue_still_enables_motors(env, monkeypatch):
    """Existing motors-on Statue (wake:statue) is unchanged."""
    g, hook, r, spawns = _guardian(env, monkeypatch)
    _asleep(g)
    g._handle_request_verb(live_contracts.VERB_WAKE, "webui", arg="statue")
    assert g._statue and g._wait_in_statue
    assert True not in spawns                  # spawn is NOT resting
    assert False in spawns or "VOLUME" in spawns
    # From Sleep the wake path restores volume and starts the motor owner
    # without the rest flag (motors come up).
    assert "VOLUME" in spawns


def test_wake_statue_from_idle_rest_energises(env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    svc = _RestingSvc(r)
    g._subconscious = svc
    g._handle_request_verb(live_contracts.VERB_WAKE, "webui", arg="statue")
    assert g._statue and g._wait_in_statue
    assert svc.energize >= 1
    assert "enable_motors" in r.calls or "wake_up" in r.calls
