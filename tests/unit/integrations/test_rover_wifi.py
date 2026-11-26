"""Offline serial protocol and startup lifecycle checks using a fake chassis."""

from __future__ import annotations

import json
import sys
import threading
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.integrations import rover_wifi as wifi

PORT = "/dev/serial/by-id/usb-test-chassis"


class Link:
    def __init__(self, *, telemetry=None, ap=0, legacy=False, silent=False, busy=False):
        self.telemetry = telemetry or {"T": 1001, "L": 0, "R": 0, "v": 12.1}
        self.ap = ap
        self.legacy = legacy
        self.silent = silent
        self.busy = busy
        self.writes = []
        self.pending = b""
        self.opened = False
        self.closed = False

    def open(self):
        assert self.dtr is False and self.rts is False
        if self.busy:
            raise OSError("serial port busy")
        self.opened = True

    def reset_input_buffer(self):
        self.pending = b""

    def write(self, payload):
        command = json.loads(payload)
        self.writes.append(command)
        if command["T"] == 130 and not self.silent:
            self.pending += b"boot noise\n" + json.dumps(self.telemetry).encode() + b"\n"
        if command["T"] == 431 and not self.legacy:
            self.pending += json.dumps({"T": 1431, "ap": self.ap}).encode() + b"\n"
        return len(payload)

    def read(self, count):
        # Split JSON across reads to exercise partial serial frames.
        chunk, self.pending = self.pending[:7], self.pending[7:]
        if not chunk:
            threading.Event().wait(0.001)
        return chunk

    def close(self):
        self.closed = True


def module_for(link):
    def serial(**kwargs):
        assert kwargs == {
            "port": None, "baudrate": 115200, "timeout": 0.1,
            "write_timeout": 1.0, "exclusive": True,
        }
        return link
    return SimpleNamespace(Serial=serial, SerialException=OSError)


@pytest.fixture(autouse=True)
def isolate(monkeypatch):
    monkeypatch.delenv("UGV_ESP32_WIFI_STOP_ON_START", raising=False)
    monkeypatch.delenv("UGV_ESP32_SERIAL_PORT", raising=False)
    monkeypatch.setattr(wifi, "REPLY_SECONDS", 0.02)


def test_disabled_default_never_imports_serial(monkeypatch):
    monkeypatch.setitem(sys.modules, "serial", None)
    assert wifi.start(threading.Event()) is None


@pytest.mark.parametrize("port", ["", "/dev/ttyAMA3", "/dev/ttyACM0",
                                 "/dev/serial/by-id/", "/dev/serial/by-id/.."])
def test_requires_explicit_stable_chassis_path(monkeypatch, port):
    monkeypatch.setenv("UGV_ESP32_WIFI_STOP_ON_START", "1")
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", port)
    monkeypatch.setitem(sys.modules, "serial", None)
    assert wifi.start(threading.Event()) is None


def test_queries_chassis_then_sends_session_stop_and_verifies():
    link = Link()
    assert wifi.stop_hotspot(module_for(link), PORT, threading.Event()) is True
    assert link.writes == [{"T": 130}, {"T": 408}, {"T": 431}]
    assert link.closed


@pytest.mark.parametrize("reason", ["silent", "busy", "invalid"])
def test_unresponsive_or_wrong_device_gets_no_wifi_command(reason):
    link = Link(
        silent=reason == "silent", busy=reason == "busy",
        telemetry={"T": 1001, "L": "invalid", "R": 0, "v": 12} if reason == "invalid" else None,
    )
    with pytest.raises((OSError, ValueError)):
        wifi.stop_hotspot(module_for(link), PORT, threading.Event())
    assert all(command["T"] == 130 for command in link.writes)
    assert link.closed


def test_legacy_firmware_is_reported_as_unverified():
    link = Link(legacy=True)
    assert wifi.stop_hotspot(module_for(link), PORT, threading.Event()) is False
    assert link.closed


def test_ap_still_on_is_a_failure():
    link = Link(ap=1)
    with pytest.raises(OSError, match="still reports"):
        wifi.stop_hotspot(module_for(link), PORT, threading.Event())
    assert link.closed


def test_cancelled_start_never_opens_the_port():
    stop = threading.Event()
    stop.set()
    link = Link()
    with pytest.raises(InterruptedError):
        wifi.stop_hotspot(module_for(link), PORT, stop)
    assert not link.opened and not link.writes


def test_cancel_during_probe_prevents_wifi_command():
    stop = threading.Event()
    link = Link()
    def read(_count):
        stop.set()
        return b""
    link.read = read
    with pytest.raises(InterruptedError):
        wifi.stop_hotspot(module_for(link), PORT, stop)
    assert link.writes == [{"T": 130}]
    assert link.closed


def test_start_retries_missing_device_and_exits_after_success(monkeypatch):
    links = [Link(busy=True), Link()]
    attempts = []
    def serial(**kwargs):
        link = links[len(attempts)]
        attempts.append(link)
        return link
    monkeypatch.setenv("UGV_ESP32_WIFI_STOP_ON_START", "1")
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", PORT)
    monkeypatch.setattr(wifi, "RETRY_SECONDS", 0.001)
    monkeypatch.setitem(sys.modules, "serial", SimpleNamespace(Serial=serial, SerialException=OSError))
    worker = wifi.start(threading.Event())
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert len(attempts) == 2
    assert all(link.closed for link in attempts)
    assert attempts[1].writes == [{"T": 130}, {"T": 408}, {"T": 431}]


def test_startup_retry_window_is_bounded(monkeypatch, caplog):
    attempts = []
    def probe(*_args):
        attempts.append(1)
        raise OSError("missing")
    clock = iter([0.0, 61.0])
    monkeypatch.setattr(wifi, "stop_hotspot", probe)
    monkeypatch.setattr(wifi.time, "monotonic", lambda: next(clock))
    wifi._run(SimpleNamespace(SerialException=OSError), PORT, threading.Event())
    assert attempts == [1]
    assert "startup retry window expired" in caplog.text


def test_missing_optional_dependency_is_nonfatal(monkeypatch):
    monkeypatch.setenv("UGV_ESP32_WIFI_STOP_ON_START", "1")
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", PORT)
    monkeypatch.setitem(sys.modules, "serial", None)
    assert wifi.start(threading.Event()) is None


def test_real_serial_lock_prevents_a_second_owner():
    import os
    import pty
    serial = pytest.importorskip("serial")

    master, slave = pty.openpty()
    try:
        with serial.Serial(os.ttyname(slave), baudrate=115200, exclusive=True):
            with pytest.raises(serial.SerialException):
                wifi.stop_hotspot(serial, os.ttyname(slave), threading.Event())
            # A competing helper must not place any command on the wire.
            import select
            assert select.select([master], [], [], 0)[0] == []
    finally:
        os.close(master)
        os.close(slave)


def _read_fixture(payload):
    def read(count):
        nonlocal payload
        chunk, payload = payload[:count], payload[count:]
        return chunk
    return SimpleNamespace(read=read)


def test_reply_accepts_match_in_final_read_across_byte_limit():
    noise_line = b"x" * 511 + b"\n"
    answer = b'{"T":1431,"ap":0}\n'
    link = _read_fixture(noise_line * 128 + answer)
    assert wifi._reply(link, threading.Event(), 1431) == {"T": 1431, "ap": 0}


def test_reply_does_not_read_more_chunks_after_crossing_byte_limit():
    noise_line = b"x" * 511 + b"\n"
    answer = b'{"T":1431,"ap":0}\n'
    link = _read_fixture(noise_line * 129 + answer)
    with pytest.raises(OSError, match="reply exceeded the read limit"):
        wifi._reply(link, threading.Event(), 1431)


def test_reply_rejects_oversized_line_when_its_newline_arrives():
    prefix, suffix = b'{"T":1431,"ap":0,"padding":"', b'"}'
    line = prefix + b"x" * (8193 - len(prefix) - len(suffix)) + suffix
    assert len(line) == 8193
    link = _read_fixture(line + b"\n")
    with pytest.raises(OSError, match="reply line exceeded the read limit"):
        wifi._reply(link, threading.Event(), 1431)
