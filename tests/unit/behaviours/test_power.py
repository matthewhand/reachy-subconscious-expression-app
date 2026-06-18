"""Contract tests for M70 — power-state controller.

Drive ``PowerController.tick()`` directly with fake detectors instead of
spinning the daemon thread — each test pins one decision branch. The override
file + contract file are isolated to ``tmp_path`` so we never touch the real
state dir or /tmp.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.behaviours import power as power_mod
from reachy_subconscious_expression_app.behaviours.power import (
    CompositePowerDetector,
    ManualOverrideDetector,
    PowerController,
    PowerSource,
    SysfsPowerDetector,
    default_detector,
    profile_for,
    read_manual_override,
    read_power_state,
    set_manual_override,
)


# ---- fixtures -----------------------------------------------------------


@pytest.fixture
def override_file(tmp_path, monkeypatch):
    """Per-test manual-override file path."""
    p = tmp_path / "power-source"
    monkeypatch.setattr(power_mod, "MANUAL_OVERRIDE_FILE", p)
    return p


@pytest.fixture
def state_file(tmp_path):
    """Per-test contract file path (passed explicitly into the controller)."""
    return tmp_path / "reachy-power-state.json"


# ---- profile mapping ----------------------------------------------------


def test_profiles_ac_enables_superior_features():
    p = profile_for(PowerSource.AC)
    assert p.antenna_listening is True
    assert p.superior_wakeword is True
    assert p.superior_tts is True
    assert p.motor_control is True


def test_profiles_battery_trims_but_keeps_motors():
    p = profile_for(PowerSource.BATTERY)
    assert p.antenna_listening is False
    assert p.superior_wakeword is False
    assert p.superior_tts is False
    assert p.motor_control is True  # robot must not go inert on battery


def test_profile_for_unknown_falls_back_to_ac():
    # Anything not in the mapping returns AC's profile.
    assert profile_for("nonsense") == profile_for(PowerSource.AC)


# ---- manual override round-trip -----------------------------------------


def test_manual_override_missing_is_none(override_file):
    assert read_manual_override() is None


def test_manual_override_ac_and_battery(override_file):
    set_manual_override("ac")
    assert read_manual_override() is PowerSource.AC
    set_manual_override("battery")
    assert read_manual_override() is PowerSource.BATTERY


def test_manual_override_auto_clears(override_file):
    set_manual_override("battery")
    assert read_manual_override() is PowerSource.BATTERY
    set_manual_override("auto")
    # "auto" persists the word but resolves to None (detector chain decides).
    assert read_manual_override() is None
    assert override_file.read_text().strip() == "auto"


def test_manual_override_rejects_garbage(override_file):
    with pytest.raises(ValueError):
        set_manual_override("plutonium")


def test_manual_override_case_insensitive(override_file):
    set_manual_override("AC")
    assert read_manual_override() is PowerSource.AC


def test_manual_override_garbage_file_reads_none(override_file):
    override_file.write_text("garbage\n")
    assert read_manual_override() is None


# ---- detectors ----------------------------------------------------------


def test_manual_override_detector(override_file):
    d = ManualOverrideDetector()
    assert d.detect() is None
    set_manual_override("battery")
    assert d.detect() is PowerSource.BATTERY


def test_sysfs_detector_none_without_root(tmp_path):
    # Point at a non-existent root -> can't tell.
    d = SysfsPowerDetector(root=str(tmp_path / "nope"))
    assert d.detect() is None


def test_sysfs_detector_reads_mains_online(tmp_path):
    root = tmp_path / "power_supply"
    mains = root / "AC"
    mains.mkdir(parents=True)
    (mains / "type").write_text("Mains\n")
    (mains / "online").write_text("1\n")
    assert SysfsPowerDetector(root=str(root)).detect() is PowerSource.AC


def test_sysfs_detector_offline_mains_with_battery_is_battery(tmp_path):
    root = tmp_path / "power_supply"
    mains = root / "AC"
    mains.mkdir(parents=True)
    (mains / "type").write_text("Mains\n")
    (mains / "online").write_text("0\n")
    bat = root / "BAT0"
    bat.mkdir(parents=True)
    (bat / "type").write_text("Battery\n")
    assert SysfsPowerDetector(root=str(root)).detect() is PowerSource.BATTERY


def test_composite_first_non_none_wins(override_file):
    class _Yes:
        def detect(self):
            return PowerSource.BATTERY

    class _No:
        def detect(self):
            return None

    c = CompositePowerDetector([_No(), _Yes()])
    assert c.detect() is PowerSource.BATTERY


def test_composite_fallback_to_ac():
    class _No:
        def detect(self):
            return None

    c = CompositePowerDetector([_No()])
    assert c.detect() is PowerSource.AC


def test_composite_swallows_detector_exceptions():
    class _Boom:
        def detect(self):
            raise RuntimeError("sensor on fire")

    class _Yes:
        def detect(self):
            return PowerSource.BATTERY

    c = CompositePowerDetector([_Boom(), _Yes()])
    assert c.detect() is PowerSource.BATTERY


def test_default_detector_chain_order():
    d = default_detector()
    assert isinstance(d, CompositePowerDetector)
    assert isinstance(d.detectors[0], ManualOverrideDetector)
    assert isinstance(d.detectors[1], SysfsPowerDetector)


# ---- controller ---------------------------------------------------------


class _FakeDetector:
    """Detector returning whatever ``source`` is set to."""

    def __init__(self, source=PowerSource.AC):
        self.source = source

    def detect(self):
        return self.source


def test_tick_writes_contract_on_first_resolution(state_file):
    det = _FakeDetector(PowerSource.AC)
    c = PowerController(detector=det, state_file=state_file)
    assert c.tick() is PowerSource.AC
    assert state_file.exists()
    data = json.loads(state_file.read_text())
    assert data["source"] == "ac"
    assert data["profile"]["antenna_listening"] is True
    assert "ts" in data


def test_tick_fires_subscriber_old_none_on_first(state_file):
    det = _FakeDetector(PowerSource.AC)
    c = PowerController(detector=det, state_file=state_file)
    events = []
    c.subscribe(lambda old, new, prof: events.append((old, new, prof)), fire_now=False)
    c.tick()
    assert len(events) == 1
    old, new, prof = events[0]
    assert old is None
    assert new is PowerSource.AC
    assert prof == profile_for(PowerSource.AC)


def test_tick_ripples_only_on_change(state_file):
    det = _FakeDetector(PowerSource.AC)
    c = PowerController(detector=det, state_file=state_file)
    events = []
    c.subscribe(lambda o, n, p: events.append((o, n)), fire_now=False)
    c.tick()  # first resolution -> fires
    c.tick()  # no change -> silent
    assert events == [(None, PowerSource.AC)]
    det.source = PowerSource.BATTERY
    c.tick()  # change -> fires
    assert events == [(None, PowerSource.AC), (PowerSource.AC, PowerSource.BATTERY)]


def test_subscribe_fire_now_for_late_subscriber(state_file):
    det = _FakeDetector(PowerSource.BATTERY)
    c = PowerController(detector=det, state_file=state_file)
    c.tick()  # resolves source
    events = []
    c.subscribe(lambda o, n, p: events.append((o, n)), fire_now=True)
    assert events == [(None, PowerSource.BATTERY)]


def test_subscribe_no_fire_when_unresolved(state_file):
    c = PowerController(detector=_FakeDetector(), state_file=state_file)
    events = []
    c.subscribe(lambda o, n, p: events.append((o, n)), fire_now=True)
    assert events == []  # nothing resolved yet


def test_subscriber_exception_is_swallowed(state_file):
    c = PowerController(detector=_FakeDetector(PowerSource.AC), state_file=state_file)

    def boom(o, n, p):
        raise RuntimeError("subscriber broke")

    good = []
    c.subscribe(boom, fire_now=False)
    c.subscribe(lambda o, n, p: good.append(n), fire_now=False)
    c.tick()  # must not raise; good subscriber still fires
    assert good == [PowerSource.AC]


def test_current_source_defaults_ac_before_tick(state_file):
    c = PowerController(detector=_FakeDetector(PowerSource.BATTERY), state_file=state_file)
    assert c.current_source() is PowerSource.AC  # unresolved default
    assert c.current_profile() == profile_for(PowerSource.AC)


def test_set_override_reresolves_and_ripples(override_file, state_file):
    # Detector falls back to AC; override forces BATTERY.
    c = PowerController(detector=default_detector(), state_file=state_file)
    events = []
    c.subscribe(lambda o, n, p: events.append(n), fire_now=False)
    c.tick()  # AC (no override, no sysfs)
    assert events == [PowerSource.AC]
    assert c.set_override("battery") is PowerSource.BATTERY
    assert events == [PowerSource.AC, PowerSource.BATTERY]
    assert c.current_source() is PowerSource.BATTERY


def test_read_power_state_roundtrip(state_file):
    c = PowerController(detector=_FakeDetector(PowerSource.AC), state_file=state_file)
    c.tick()
    data = read_power_state(state_file)
    assert data is not None
    assert data["source"] == "ac"


def test_read_power_state_missing_is_none(tmp_path):
    assert read_power_state(tmp_path / "nope.json") is None


def test_start_is_idempotent_and_stop_joins(state_file):
    """Threaded lifecycle (previously untested): a 2nd start() returns the SAME
    thread (no duplicate poller double-writing the contract), stop() joins so
    the thread is actually dead, and the controller is restartable after stop
    (the _stop event is re-cleared)."""
    det = _FakeDetector(PowerSource.AC)
    c = PowerController(detector=det, state_file=state_file)
    t1 = c.start()
    try:
        assert c.start() is t1          # idempotent — no second thread spawned
        assert t1.is_alive()
    finally:
        c.stop()
    assert not t1.is_alive()            # stop() joined it
    t3 = c.start()                      # restartable (_stop was cleared)
    try:
        assert t3 is not t1 and t3.is_alive()
    finally:
        c.stop()
    assert not t3.is_alive()
