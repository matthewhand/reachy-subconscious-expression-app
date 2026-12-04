"""Optional session-only ESP32 Wi-Fi shutdown for a USB-attached rover."""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager

log = logging.getLogger("rover-wifi")

RETRY_SECONDS = 5.0
STARTUP_SECONDS = 60.0
REPLY_SECONDS = 2.0
REPLY_BYTE_LIMIT = 65536
REPLY_LINE_LIMIT = 8192


def _reply(
    link, stop: threading.Event, reply_type: int, *, request_id: int | None = None,
    timeout: float | None = None,
) -> dict | None:
    deadline = time.monotonic() + (REPLY_SECONDS if timeout is None else timeout)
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
            if not isinstance(value, dict) or value.get("T") != reply_type:
                continue
            if request_id is None or (
                type(value.get("request_id")) is int and value["request_id"] == request_id
            ):
                return value
        # Finish examining the last bounded read before rejecting excess noise.
        if received > REPLY_BYTE_LIMIT:
            raise OSError("ESP32 reply exceeded the read limit")
    if stop.is_set():
        raise InterruptedError("app stopping")
    return None


def _send(link, stop: threading.Event, command: int | dict) -> None:
    if stop.is_set():
        raise InterruptedError("app stopping")
    frame = {"T": command} if isinstance(command, int) else command
    payload = json.dumps(frame, separators=(",", ":"), allow_nan=False).encode() + b"\n"
    if link.write(payload) != len(payload):
        raise OSError("ESP32 query write was incomplete")


@contextmanager
def open_chassis(serial, port: str, stop: threading.Event):
    """Own the selected chassis port exclusively and verify live telemetry."""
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
            type(telemetry.get(key)) in (int, float)
            and -sys.float_info.max <= telemetry[key] <= sys.float_info.max
            for key in ("L", "R", "v")
        ):
            raise ValueError("invalid chassis telemetry response")
        yield link
    finally:
        link.close()


def stop_hotspot(serial, port: str, stop: threading.Event) -> bool:
    """Probe the chassis, send T:408, and check the reported AP state."""
    with open_chassis(serial, port, stop) as link:
        _send(link, stop, 408)
        _send(link, stop, 431)
        wifi = _reply(link, stop, 1431)
        if wifi is None:
            return False
        if wifi.get("ap") != 0:
            raise OSError("ESP32 still reports its hotspot enabled")
        return True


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


def valid_chassis_port(port: str) -> bool:
    prefix = "/dev/serial/by-id/"
    name = port.removeprefix(prefix)
    return port.startswith(prefix) and name not in {"", ".", ".."} and "/" not in name


def _serial_worker(serial, port, stop, *, wifi: bool, charge: bool) -> None:
    if wifi:
        _run(serial, port, stop)
    if charge and not stop.is_set():
        from . import rover_charge
        rover_charge.monitor(serial, port, stop)


def start(stop: threading.Event) -> threading.Thread | None:
    """Run the opt-in rover USB features in a single startup worker."""
    from . import rover_charge

    wifi = os.environ.get("UGV_ESP32_WIFI_STOP_ON_START", "").strip().lower() in {
        "1", "true", "yes", "on",
    }
    charge = rover_charge.monitor_enabled()
    if not (wifi or charge) or stop.is_set():
        return None
    port = os.environ.get("UGV_ESP32_SERIAL_PORT", "").strip()
    if not valid_chassis_port(port):
        log.error("Rover USB features need UGV_ESP32_SERIAL_PORT set to the chassis by-id path")
        return None
    try:
        import serial
    except ImportError:
        log.error("Rover USB features need the optional rover dependency")
        return None
    thread = threading.Thread(
        target=_serial_worker, args=(serial, port, stop),
        kwargs={"wifi": wifi, "charge": charge}, name="rover-usb", daemon=True,
    )
    try:
        thread.start()
    except RuntimeError:
        log.exception("Rover USB worker could not start")
        return None
    return thread
