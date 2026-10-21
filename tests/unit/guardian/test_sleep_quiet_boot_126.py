"""Sleep (quiet) — boot inside the window, deliberate wake not re-slept,
window end unlocks without waking."""

from __future__ import annotations

import json

from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.behaviours import sleep_lock
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_sleep_lock import (  # noqa: F401
    _asleep, _guardian, _join_fade, env,
)


def test_boot_inside_window_sleeps_locked_without_prior_file(env):
    """Restart mid-window: no leftover lock file, still boot sleep-locked."""
    assert sleep_lock.lock_file().exists() is False
    g, _ = _guardian(env, state=State.IDLE)
    assert g._apply_boot_sleep_lock() is True
    assert g.state.current == State.SLEEPING
    assert sleep_lock.is_locked()


def test_boot_outside_window_does_not_invent_a_lock(env):
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g, _ = _guardian(env, state=State.IDLE)
    assert g._apply_boot_sleep_lock() is False
    assert g.state.current == State.IDLE
    assert not sleep_lock.is_locked()


def test_deliberate_wake_notes_held_wake_so_scheduler_backs_off(env):
    g, _ = _asleep(env)
    assert sleep_lock.is_locked()
    assert g.wake(reason="request:webui", deliberate=True) is True
    assert night_volume.held_wake() is True
    assert night_volume.should_sleep_locked_now() is False


def test_daytime_deliberate_wake_does_not_note_held_wake(env):
    """Wake outside the quiet window must not suppress tonight's lock."""
    # start==end is the is_night() degenerate-window rule (always False),
    # so this config is "outside the window" at any clock time — not a
    # 00:00 midnight instant.
    (env / "night-volume.json").write_text(json.dumps({
        "enabled": True, "start": "00:00", "end": "00:00",
    }))
    g, _ = _asleep(env)
    assert g.wake(reason="request:webui", deliberate=True) is True
    assert night_volume.held_wake() is False


def test_daytime_sleep_unlock_does_not_note_held_wake(env):
    # Same degenerate start==end window as above: always daytime.
    (env / "night-volume.json").write_text(json.dumps({
        "enabled": True, "start": "00:00", "end": "00:00",
    }))
    g, _ = _asleep(env)
    g._sleep_unlock(reason="voice")
    assert night_volume.held_wake() is False


def test_sleep_unlock_notes_held_wake(env):
    g, _ = _asleep(env)
    g._sleep_unlock(reason="voice")
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()
    assert night_volume.held_wake() is True


def test_window_end_unlocks_without_waking(env):
    g, _ = _asleep(env)
    assert g.state.current == State.SLEEPING
    (env / "night-volume.json").write_text(json.dumps({"enabled": False}))
    g._reconcile_scheduled_sleep_lock()
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()
    assert g._spawned == []  # did not wake / spawn subconscious
