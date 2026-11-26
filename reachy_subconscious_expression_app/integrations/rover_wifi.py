"""Optional session-only ESP32 Wi-Fi shutdown for a USB-attached rover."""

from __future__ import annotations

import json
import logging
import os
import threading
import time

log = logging.getLogger("rover-wifi")

RETRY_SECONDS = 5.0
STARTUP_SECONDS = 60.0
REPLY_SECONDS = 2.0
REPLY_BYTE_LIMIT = 65536
REPLY_LINE_LIMIT = 8192


def _reply(link, stop: threading.Event, reply_type: int) -> dict | None:
    deadline = time.monotonic() + REPLY_SECONDS
    pending = b""
    received = 0
    while not stop.is_set() and time.monotonic() < deadline:
        chunk = link.read(512)
        received += len(chunk)
        pending += chunk
        lines = pending.split(b"\n")
        pending = lines.pop()
        if len(pending) > REPLY_LINE_LIMIT:
            raise OSError("ESP32 reply line exceeded the read limit")
        for line in lines:
            if len(line) > REPLY_LINE_LIMIT:
                raise OSError("ESP32 reply line exceeded the read limit")
            try:
                value = json.loads(line)
            except (ValueError, UnicodeDecodeError):
                continue
            if isinstance(value, dict) and value.get("T") == reply_type:
                return value
        # Finish examining the last bounded read before rejecting excess noise.
        if received > REPLY_BYTE_LIMIT:
            raise OSError("ESP32 reply exceeded the read limit")
    if stop.is_set():
        raise InterruptedError("app stopping")
    return None


def _send(link, stop: threading.Event, command: int) -> None:
    if stop.is_set():
        raise InterruptedError("app stopping")
    payload = json.dumps({"T": command}, separators=(",", ":")).encode() + b"\n"
    if link.write(payload) != len(payload):
        raise OSError("ESP32 query write was incomplete")


def stop_hotspot(serial, port: str, stop: threading.Event) -> bool:
    """Probe the chassis, send T:408, and verify AP-off when T:431 is supported.

    Return True for a reported AP-off state and False for an unverified send.
    No firmware, saved boot configuration, motor or host-claim command is sent.
    """
    if stop.is_set():
        raise InterruptedError("app stopping")
    link = serial.Serial(
        port=None, baudrate=115200, timeout=0.1, write_timeout=1.0,
        exclusive=True,
    )
    try:
        # Set before opening, following the rover board's USB serial convention.
        link.dtr = False
        link.rts = False
        link.port = port
        link.open()
        link.reset_input_buffer()
        _send(link, stop, 130)
        telemetry = _reply(link, stop, 1001)
        if telemetry is None:
            raise TimeoutError("no chassis telemetry response")
        if not all(
            isinstance(telemetry.get(key), (int, float))
            and not isinstance(telemetry[key], bool)
            for key in ("L", "R", "v")
        ):
            raise ValueError("invalid chassis telemetry response")
        _send(link, stop, 408)
        _send(link, stop, 431)
        wifi = _reply(link, stop, 1431)
        if wifi is None:
            return False
        if wifi.get("ap") != 0:
            raise OSError("ESP32 still reports its hotspot enabled")
        return True
    finally:
        link.close()


def _run(serial, port: str, stop: threading.Event) -> None:
    deadline = time.monotonic() + STARTUP_SECONDS
    while not stop.is_set():
        try:
            verified = stop_hotspot(serial, port, stop)
        except InterruptedError:
            return
        except (OSError, ValueError, serial.SerialException) as exc:
            log.warning("ESP32 Wi-Fi shutdown pending: %s", exc)
        else:
            if verified:
                log.info("ESP32 Wi-Fi shutdown verified: controller reports AP off")
            else:
                log.warning("ESP32 T:408 sent; AP shutdown is unverified (no Wi-Fi status reply)")
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            log.error("ESP32 Wi-Fi shutdown unverified: startup retry window expired")
            return
        if stop.wait(min(RETRY_SECONDS, remaining)):
            return


def start(stop: threading.Event) -> threading.Thread | None:
    """Start a bounded startup worker when the operator has opted in."""
    if os.environ.get("UGV_ESP32_WIFI_STOP_ON_START", "").strip().lower() not in {
        "1", "true", "yes", "on",
    }:
        return None
    port = os.environ.get("UGV_ESP32_SERIAL_PORT", "").strip()
    prefix = "/dev/serial/by-id/"
    name = port.removeprefix(prefix)
    if not port.startswith(prefix) or name in {"", ".", ".."} or "/" in name:
        log.error("ESP32 Wi-Fi shutdown needs UGV_ESP32_SERIAL_PORT set to the chassis by-id path")
        return None
    if stop.is_set():
        return None
    try:
        import serial
    except ImportError:
        log.error("ESP32 Wi-Fi shutdown needs the optional rover dependency")
        return None
    thread = threading.Thread(
        target=_run, args=(serial, port, stop), name="rover-wifi-startup", daemon=True,
    )
    try:
        thread.start()
    except RuntimeError:
        log.exception("ESP32 Wi-Fi shutdown worker could not start")
        return None
    return thread
