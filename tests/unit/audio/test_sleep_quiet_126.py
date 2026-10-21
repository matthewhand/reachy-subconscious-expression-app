"""Issue follow-up to #123 — Sleep (quiet) window starts/ends via night_volume.

TDD: window start while idle, mid-chat wait, boot inside the window,
deliberate wake not re-slept, window end unlocks without waking.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from reachy_subconscious_expression_app.audio import night_volume as nv


class FakeVolume:
    def __init__(self, current=80):
        self.current = current
        self.sets = []

    def current_percent(self):
        return self.current

    def set_percent(self, p):
        self.sets.append(int(p))
        self.current = int(p)
        return True


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    monkeypatch.setenv("REACHY_SLEEP_LOCK_FILE", str(tmp_path / "sleep-lock"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    monkeypatch.delenv("REACHY_SLEEP_LOCK_SCOPE", raising=False)
    for var in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT,
                nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(
        nv.NightVolumeScheduler, "_sfx_master_muted",
        staticmethod(lambda: False),
    )
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "1")
    return tmp_path


def at(hhmm: str) -> datetime:
    h, m = hhmm.split(":")
    return datetime(2026, 10, 21, int(h), int(m))


def test_window_start_while_idle_requests_scheduled_sleep(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    reqs = []
    monkeypatch.setattr(nv, "request_scheduled_sleep",
                        lambda: reqs.append("sleep") or True)
    sched = nv.NightVolumeScheduler(controller=FakeVolume())
    verdict = sched.tick(at("20:00"))
    assert verdict in ("sleep-requested", "dimmed")
    assert reqs == ["sleep"]
    assert nv._read_state_file().get("sleep_requested") is True


def test_window_start_mid_chat_waits_then_sleeps(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    reqs = []
    monkeypatch.setattr(nv, "request_scheduled_sleep",
                        lambda: reqs.append("sleep") or True)
    monkeypatch.setattr(nv, "_chat_wait_s", lambda: 60.0)
    chat = {"on": True}
    sched = nv.NightVolumeScheduler(
        controller=FakeVolume(), chat_active_fn=lambda: chat["on"],
    )
    assert sched.tick(at("20:01")) == "deferred-chat"
    assert reqs == []
    chat["on"] = False
    verdict = sched.tick(at("20:02"))
    assert verdict in ("sleep-requested", "re-dimmed")
    assert reqs == ["sleep"]


def test_window_start_mid_chat_idle_timeout_sleeps_anyway(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    reqs = []
    monkeypatch.setattr(nv, "request_scheduled_sleep",
                        lambda: reqs.append("sleep") or True)
    monkeypatch.setattr(nv, "_chat_wait_s", lambda: 0.0)
    sched = nv.NightVolumeScheduler(
        controller=FakeVolume(), chat_active_fn=lambda: True,
    )
    assert sched.tick(at("20:01")) == "deferred-chat"
    assert reqs == []
    assert sched.tick(at("20:02")) == "sleep-requested"
    assert reqs == ["sleep"]


def test_deliberate_wake_inside_window_is_not_re_slept(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    nv.note_held_wake()
    reqs = []
    monkeypatch.setattr(nv, "request_scheduled_sleep",
                        lambda: reqs.append("sleep") or True)
    sched = nv.NightVolumeScheduler(controller=FakeVolume(current=15))
    nv._write_state_file({**nv._read_state_file(),
                          "applied_phase": "night", "pre_night_volume": 80})
    assert sched.tick(at("23:00")) == "noop"
    assert reqs == []


def test_window_end_clears_held_wake_and_does_not_wake():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    nv.note_held_wake()
    nv._write_state_file({**nv._read_state_file(),
                          "applied_phase": "night", "pre_night_volume": 80,
                          "sleep_requested": True})
    sched = nv.NightVolumeScheduler(controller=FakeVolume(current=15))
    assert sched.tick(at("08:00")) == "restored"
    assert nv.held_wake() is False
    assert nv._read_state_file().get("sleep_requested") is not True


def test_should_sleep_locked_now_false_when_held_or_day():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    assert nv.should_sleep_locked_now(now=at("23:00")) is True
    assert nv.should_sleep_locked_now(now=at("12:00")) is False
    nv.note_held_wake()
    assert nv.should_sleep_locked_now(now=at("23:00")) is False


def test_note_held_wake_if_night_skips_daytime():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    assert nv.note_held_wake_if_night(now=at("12:00")) is False
    assert nv.held_wake() is False


def test_note_held_wake_if_night_notes_during_night():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    assert nv.note_held_wake_if_night(now=at("23:00")) is True
    assert nv.held_wake() is True


def test_window_start_clears_stale_held_wake_and_sleeps(monkeypatch):
    """A leftover daytime held_wake must not suppress tonight's lock."""
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    nv.note_held_wake()
    assert nv.held_wake() is True
    reqs = []
    monkeypatch.setattr(nv, "request_scheduled_sleep",
                        lambda: reqs.append("sleep") or True)
    sched = nv.NightVolumeScheduler(controller=FakeVolume())
    verdict = sched.tick(at("20:00"))
    assert nv.held_wake() is False
    assert reqs == ["sleep"]
    assert verdict in ("sleep-requested", "dimmed")


def test_window_end_defers_flag_clear_while_sleeping(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=15)
    nv.note_held_wake()
    nv._write_state_file({**nv._read_state_file(),
                          "applied_phase": "night", "pre_night_volume": 80,
                          "sleep_requested": True})
    monkeypatch.setattr(nv, "_robot_sleeping", lambda: True)
    sched = nv.NightVolumeScheduler(controller=FakeVolume(current=15))
    assert sched.tick(at("08:00")) == "deferred-sleeping"
    assert nv.held_wake() is True
    monkeypatch.setattr(nv, "_robot_sleeping", lambda: False)
    assert sched.tick(at("08:01")) == "restored"
    assert nv.held_wake() is False


def test_request_scheduled_sleep_writes_quiet_verb(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts
    req = tmp_path / "req.txt"
    monkeypatch.setattr(live_contracts, "guardian_request_file", lambda: req)
    assert nv.request_scheduled_sleep() is True
    text = req.read_text(encoding="utf-8")
    assert "sleep:quiet" in text
    assert "goodbye" not in text.lower()
