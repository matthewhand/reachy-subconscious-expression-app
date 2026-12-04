"""Rover UART contract exercises without an actual serial device."""

from __future__ import annotations

import json
import sys
import threading
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.integrations import rover_charge as charge
from tests.unit.integrations.test_rover_wifi import Link, PORT, module_for


class Chassis(Link):
    def __init__(self):
        super().__init__()
        self.state = "disconnected"
        self.boot = 8
        self.epoch = 2
        self.ack = True
        self.stale = False
        self.stop_event = None

    def write(self, payload):
        if payload == b"\n":
            return 1
        super().write(payload)
        command = self.writes[-1]
        if command["T"] == 432:
            response = {
                "T": 1432, "request_id": command["request_id"],
                "state": self.state, "locked": self.state != "disconnected",
                "charge_boot_id": self.boot,
                "charge_epoch": self.epoch if self.state == "disconnected" else 0,
            }
            if self.stale:
                response["request_id"] += 1
            self.pending += json.dumps(response).encode() + b"\n"
        if command["T"] == 13 and "request_id" in command and self.ack is not None:
            self.pending += json.dumps({
                "T": 1433, "request_id": command["request_id"], "accepted": self.ack,
            }).encode() + b"\n"
        return len(payload)

    def read(self, count):
        chunk = super().read(count)
        if chunk and not self.pending and self.stop_event and self.writes[-1]["T"] == 432:
            # Cancellation after the completed status frame.
            self.stop_event.set()
        return chunk


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    monkeypatch.delenv("UGV_ESP32_CHARGE_MONITOR", raising=False)
    monkeypatch.setenv("REACHY_ROVER_CHARGE_STATUS_FILE", str(tmp_path / "charge.json"))
    monkeypatch.setattr(charge, "REPLY_TIMEOUT", 0.025)


def drives(link):
    return [cmd for cmd in link.writes if cmd["T"] == 13 and (cmd["X"] or cmd["Z"])]


def test_drive_uses_one_current_intent_and_correlated_controller_ack():
    scr = Chassis()
    session = charge.ChargeSession(scr, threading.Event())
    intent = session.capture_intent()
    session.write_velocity(intent, 0.1, 0.2)
    assert [cmd["T"] for cmd in scr.writes] == [432, 432, 13]
    assert drives(scr)[0]["charge_boot_id"] == scr.boot
    assert drives(scr)[0]["charge_epoch"] == scr.epoch
    with pytest.raises(charge.DriveRefused):
        session.write_velocity(intent, 0.1, 0.2)
    assert len(drives(scr)) == 1


def test_input_age_starts_before_chassis_status_round_trip(monkeypatch):
    link = Chassis()
    session = charge.ChargeSession(link, threading.Event())
    ticks = iter([10.0, 10.0 + charge.INTENT_AGE + 0.1])
    monkeypatch.setattr(charge, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    with pytest.raises(charge.DriveRefused, match="fresh operator input required"):
        session.capture_intent()
    assert not drives(link)


@pytest.mark.parametrize("change", ["epoch", "boot", "state", "old_status"])
def test_old_intent_cannot_be_restamped_after_a_trip(change):
    link = Chassis()
    session = charge.ChargeSession(link, threading.Event())
    intent = session.capture_intent()
    if change == "state":
        link.state = "connected"
    elif change == "old_status":
        link.stale = True
    else:
        setattr(link, change, getattr(link, change) + 1)
    with pytest.raises(charge.DriveRefused):
        session.write_velocity(intent, 0.1, 0.2)
    assert drives(link) == []


@pytest.mark.parametrize("ack", [False, None])
def test_no_retry_on_refused_or_unconfirmed_command_and_sends_literal_stop(ack):
    link = Chassis()
    link.ack = ack
    session = charge.ChargeSession(link, threading.Event())
    with pytest.raises(charge.DriveRefused, match="refused or unconfirmed"):
        session.write_velocity(session.capture_intent(), 0.1, 0.2)
    assert len(drives(link)) == 1
    assert link.writes[-1] == {"T": 13, "X": 0, "Z": 0}


def test_stop_is_available_with_a_connected_cable_and_invalidates_intent():
    link = Chassis()
    session = charge.ChargeSession(link, threading.Event())
    intent = session.capture_intent()
    link.state = "connected"
    session.stop_wheels()
    assert link.writes[-1]["T"] == 13 and link.writes[-1]["X"] == link.writes[-1]["Z"] == 0
    assert "charge_epoch" not in link.writes[-1]
    with pytest.raises(charge.DriveRefused):
        session.write_velocity(intent, 0.1, 0.2)
    assert not drives(link)


def test_default_is_off_and_boundaries_do_not_publish_boot_or_epoch(monkeypatch):
    assert charge.public_status() is None
    monkeypatch.setenv("UGV_ESP32_CHARGE_MONITOR", "1")
    assert charge.public_status()["locked"]
    now = live_contracts.time.monotonic()
    assert live_contracts.write_rover_charge_status("disconnected")
    assert charge.public_status() == {
        "state": "disconnected", "locked": False, "message": charge.MESSAGES["disconnected"],
    }
    monkeypatch.setattr(live_contracts.time, "monotonic", lambda: now + 2.0)
    assert charge.public_status()["state"] == "unavailable"


def test_monitor_owns_one_verified_link_and_only_sends_queries(monkeypatch):
    link = Chassis()
    stop = threading.Event()
    link.stop_event = stop
    charge.monitor(module_for(link), PORT, stop)
    assert [cmd["T"] for cmd in link.writes] == [130, 432]
    assert link.closed
    assert live_contracts.read_rover_charge_status() == "unavailable"


def test_wifi_and_monitor_share_the_worker_and_cancel_in_order(monkeypatch):
    monkeypatch.setenv("UGV_ESP32_CHARGE_MONITOR", "1")
    monkeypatch.setenv("UGV_ESP32_WIFI_STOP_ON_START", "1")
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", PORT)
    hotspot, status = Link(), Chassis()
    stop = threading.Event()
    status.stop_event = stop
    sequence = iter([hotspot, status])

    def open_link(**kwargs):
        link = next(sequence)
        if link is status:
            assert hotspot.closed
        return link

    serial = module_for(hotspot)
    serial.Serial = open_link
    monkeypatch.setitem(sys.modules, "serial", serial)
    worker = charge.wire.start(stop)
    assert worker is not None
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert hotspot.closed and status.closed
    assert [cmd["T"] for cmd in hotspot.writes] == [130, 408, 431]
    assert [cmd["T"] for cmd in status.writes] == [130, 432]
