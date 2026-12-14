"""Sunday-only sleep-quiet extension; offline clock and state-path tests."""
from datetime import datetime
import pytest
from reachy_subconscious_expression_app.audio import night_volume as nv


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(nv, "STATE_FILE", tmp_path / "night-volume.json")
    for k in (nv.ENV_ENABLED, nv.ENV_START, nv.ENV_END, nv.ENV_PCT, nv.ENV_QUIET_NOTIF):
        monkeypatch.delenv(k, raising=False)


def dt(day: int, hour: int, minute: int = 0):
    return datetime(2026, 11, day, hour, minute)


def test_sunday_end_only_extends_saturday_night_and_not_sunday_night():
    nv.set_config(enabled=True, start="20:00", end="08:00", sunday_end="09:00")
    assert nv.config()["end"] == "08:00"
    assert nv.config()["sunday_end"] == "09:00"
    assert nv.status(datetime(2026, 10, 31, 19, 59))["phase"] == "day"
    assert nv.status(datetime(2026, 10, 31, 20, 0))["phase"] == "night"
    assert nv.status(dt(1, 8))["phase"] == "night"
    assert nv.status(dt(1, 8, 59))["phase"] == "night"
    assert nv.status(dt(1, 9))["phase"] == "day"
    assert nv.status(dt(1, 20))["phase"] == "night"
    assert nv.status(dt(2, 7, 59))["phase"] == "night"
    assert nv.status(dt(2, 8))["phase"] == "day"
    assert nv.status(dt(8, 8, 30))["phase"] == "night"
    assert nv.status(dt(9, 8, 30))["phase"] == "day"


def test_sunday_volume_cap_sleep_gate_and_weekday_normal():
    nv.set_config(enabled=True, start="20:00", end="08:00", sunday_end="09:00", volume_pct=1)
    assert nv.cap_raise(100, now=dt(1, 8, 30)) == 1
    assert nv.should_sleep_locked_now(now=dt(1, 8, 30))
    assert nv.cap_raise(100, now=dt(2, 8, 30)) == 100
    assert not nv.should_sleep_locked_now(now=dt(2, 8, 30))


def test_night_scheduler_uses_effective_sunday_end_for_saturday_notification_hold(monkeypatch):
    nv.set_config(enabled=True, start="20:00", end="08:00", sunday_end="09:00",
                  volume_pct=1, quiet_notifications=True)
    monkeypatch.setattr(nv.NightVolumeScheduler, "_sfx_master_muted", staticmethod(lambda: False))
    monkeypatch.setattr(nv, "request_scheduled_sleep", lambda: False)  # No guardian writes in tests.
    class Volume:
        def current_percent(self): return 70
        def set_percent(self, pct): return True
    deadlines = []
    sched = nv.NightVolumeScheduler(controller=Volume(), quiet_fn=deadlines.append)
    sched.tick(datetime(2026, 10, 31, 20, 0))
    assert len(deadlines) == 1 and 13 * 3600 - 60 < deadlines[-1] < 13 * 3600 + 60
    sched.tick(dt(1, 8, 30))
    assert nv.status(dt(1, 8, 30))["phase"] == "night"
    assert len(deadlines) == 1  # The same deadline must not be rewritten.


def test_sunday_override_validation_clear_and_unchanged_defaults():
    assert "sunday_end" not in nv.config()
    with pytest.raises(ValueError):
        nv.set_config(sunday_end="25:00")
    with pytest.raises(ValueError):
        nv.set_config(sunday_end="20:00", start="20:00")
    nv.set_config(start="20:00", end="08:00", sunday_end="09:00", volume_pct=1)
    assert nv.config()["sunday_end"] == "09:00"
    nv.set_config(sunday_end="")
    assert "sunday_end" not in nv.config()
    assert nv.config()["volume_pct"] == 1


def test_guardian_scheduled_lock_uses_sunday_effective_end(monkeypatch):
    """The guardian must not release the Sunday sleep lock at 08:00."""
    from reachy_subconscious_expression_app.behaviours import sleep_lock

    nv.set_config(enabled=True, start="20:00", end="08:00", sunday_end="09:00")
    monkeypatch.delenv(sleep_lock.ENV_ENABLED, raising=False)
    monkeypatch.setenv(sleep_lock.ENV_SCOPE, sleep_lock.SCOPE_SCHEDULED)

    class Clock:
        current = dt(1, 8, 0)

        @classmethod
        def now(cls):
            return cls.current

    monkeypatch.setattr(sleep_lock, "datetime", Clock)
    for when, expected in (
        (datetime(2026, 10, 31, 19, 59), False),
        (datetime(2026, 10, 31, 20, 0), True),
        (dt(1, 7, 59), True),
        (dt(1, 8, 0), True),
        (dt(1, 8, 59), True),
        (dt(1, 9, 0), False),
        (dt(1, 20, 0), True),
        (dt(2, 7, 59), True),
        (dt(2, 8, 0), False),
        (dt(8, 8, 30), True),
        (dt(9, 8, 30), False),
    ):
        Clock.current = when
        assert sleep_lock.scheduler_locks() is expected, (when, expected)
        assert sleep_lock.should_lock_for("request:quiet") is expected


def test_sunday_override_rejects_daytime_window_and_preserves_prior_config():
    nv.set_config(enabled=True, start="08:00", end="20:00", volume_pct=1)
    with pytest.raises(ValueError):
        nv.set_config(sunday_end="21:00")
    assert "sunday_end" not in nv.config()
    assert nv.status(dt(1, 20, 30))["phase"] == "day"


def test_existing_invalid_daytime_sunday_override_is_ignored(tmp_path):
    import json

    nv.STATE_FILE.write_text(json.dumps({
        "enabled": True, "start": "08:00", "end": "20:00",
        "sunday_end": "21:00", "volume_pct": 1,
    }))
    assert "sunday_end" not in nv.config()
    assert nv.status(dt(1, 20, 30))["phase"] == "day"


def test_sunday_override_cannot_shortcut_sleep_before_regular_end():
    nv.set_config(enabled=True, start="20:00", end="08:00", volume_pct=1)
    with pytest.raises(ValueError):
        nv.set_config(sunday_end="07:00")
    assert "sunday_end" not in nv.config()
    assert nv.status(dt(1, 7, 30))["phase"] == "night"


def test_shortening_sunday_quiet_by_invalid_persisted_override_is_ignored():
    import json

    nv.STATE_FILE.write_text(json.dumps({
        "enabled": True, "start": "20:00", "end": "08:00",
        "sunday_end": "07:00", "volume_pct": 1,
    }))
    assert "sunday_end" not in nv.config()
    assert nv.status(dt(1, 7, 30))["phase"] == "night"


@pytest.mark.parametrize("start, expected_hours", [
    # First Sunday in October: local wall clock skips an hour (12 actual hours).
    ("2026-10-03T20:00:00+10:00", 12.0),
    # First Sunday in April: local wall clock repeats an hour (14 actual hours).
    ("2027-04-03T20:00:00+11:00", 14.0),
])
def test_sunday_quiet_deadline_respects_dst(start, expected_hours):
    from zoneinfo import ZoneInfo

    # Fixed-offset inputs are converted to the named Australia/Sydney timezone,
    # which retains DST transition rules for the following morning.
    when = datetime.fromisoformat(start).astimezone(ZoneInfo("Australia/Sydney"))
    seconds = nv.NightVolumeScheduler._seconds_until_end(when, "09:00")
    assert seconds == expected_hours * 3600


@pytest.mark.parametrize("when, expected_hours", [
    (datetime(2026, 10, 3, 20, 0), 12),
    (datetime(2027, 4, 3, 20, 0), 14),
])
def test_naive_robot_local_clock_notification_deadline_handles_dst(
    monkeypatch, when, expected_hours,
):
    import time

    if not hasattr(time, "tzset"):
        pytest.skip("requires POSIX system local timezone semantics")
    try:
        with monkeypatch.context() as m:
            m.setenv("TZ", "Australia/Sydney")
            time.tzset()
            assert nv.NightVolumeScheduler._seconds_until_end(
                when, "09:00",
            ) == expected_hours * 3600
    finally:
        # Restore libc's TZ even when a regression assertion fails.
        time.tzset()


def test_notification_hold_callback_respects_sydney_autumn_clock_reversal():
    from zoneinfo import ZoneInfo

    nv.set_config(enabled=True, start="20:00", end="08:00",
                  sunday_end="09:00", quiet_notifications=True)
    durations = []
    scheduler = nv.NightVolumeScheduler(controller=object(), quiet_fn=durations.append)
    saturday = datetime(2027, 4, 3, 20, 0, tzinfo=ZoneInfo("Australia/Sydney"))
    scheduler._maybe_hold_notifications(saturday, nv.config())
    assert durations == [14 * 3600]
    assert scheduler._last_quiet_until == (saturday.timestamp() + 14 * 3600)
