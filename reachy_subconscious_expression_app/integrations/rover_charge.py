"""Charge-aware rover UART adapter and optional read-only monitor."""

from __future__ import annotations

import itertools
import logging
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from ..core import live_contracts
from ..rover import protocol
from . import rover_wifi as wire

log = logging.getLogger(__name__)
REPLY_TIMEOUT = 0.4
INTENT_AGE = 0.6
MONITOR_INTERVAL = 0.4
PORT_RETRY = 2.0
MESSAGES = {
    "unavailable": "Cable status unavailable · Motion locked",
    "connected": "Cable connected · Motion locked",
    "settling": "Checking cable is disconnected · Motion locked",
    "disconnected": "Cable disconnected · Charging interlock clear",
}


class DriveRefused(RuntimeError):
    """This request cannot be sent or could not be confirmed by the controller."""


@dataclass(frozen=True, slots=True)
class InterlockStatus:
    state: str
    boot_id: int
    epoch: int


@dataclass(frozen=True, slots=True)
class DriveIntent:
    status: InterlockStatus
    issued_at: float


def monitor_enabled() -> bool:
    return os.environ.get("UGV_ESP32_CHARGE_MONITOR", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def _word(value: object) -> bool:
    return type(value) is int and 0 <= value < 2**32


def decode_status(frame: dict) -> InterlockStatus:
    state = frame.get("state")
    boot = frame.get("charge_boot_id")
    epoch = frame.get("charge_epoch")
    if not isinstance(state, str) or state not in MESSAGES or not _word(boot) or not _word(epoch):
        raise ValueError("invalid chassis interlock status")
    clear = state == "disconnected"
    if frame.get("locked") is not (not clear) or (epoch != 0) != clear or (clear and boot == 0):
        raise ValueError("inconsistent chassis interlock status")
    return InterlockStatus(state, boot, epoch)


class ChargeSession:
    """A session on one already verified, exclusively owned chassis UART.

    The wheel owner captures authority when fresh operator input arrives.
    The optional charge monitor only reads status.
    """

    def __init__(self, link, stop: threading.Event, *, write_lock=None):
        self._link = link
        self._stop = stop
        self._ids = itertools.count(secrets.randbelow(2**32))
        self._lock = threading.Lock()
        self._write_lock = write_lock if write_lock is not None else threading.Lock()
        self._intent: DriveIntent | None = None

    def _roundtrip(self, payload: dict, reply_type: int) -> dict:
        request_id = next(self._ids) % (2**32 - 1) + 1
        with self._write_lock:
            wire._send(self._link, self._stop, {**payload, "request_id": request_id})
        reply = wire._reply(
            self._link, self._stop, reply_type, request_id=request_id, timeout=REPLY_TIMEOUT,
        )
        if reply is None:
            raise TimeoutError("no correlated chassis reply")
        return reply

    def _status(self) -> InterlockStatus:
        return decode_status(self._roundtrip({"T": 432}, 1432))

    def read_status(self) -> InterlockStatus:
        with self._lock:
            return self._status()

    def capture_intent(self) -> DriveIntent:
        issued_at = time.monotonic()
        with self._lock:
            self._intent = None
            try:
                status = self._status()
            except (OSError, ValueError) as error:
                raise DriveRefused("chassis interlock unavailable") from error
            if status.state != "disconnected":
                raise DriveRefused(MESSAGES[status.state])
            if time.monotonic() - issued_at >= INTENT_AGE:
                raise DriveRefused("fresh operator input required")
            self._intent = DriveIntent(status, issued_at)
            return self._intent

    def write_velocity(self, intent: DriveIntent, linear: float, angular: float) -> None:
        if not all(
            type(value) in (int, float) and -sys.float_info.max <= value <= sys.float_info.max
            for value in (linear, angular)
        ):
            raise ValueError("velocity must be finite")
        if linear == 0 and angular == 0:
            self.stop_wheels()
            return
        with self._lock:
            if (self._intent is None or self._intent is not intent
                    or time.monotonic() - intent.issued_at >= INTENT_AGE):
                raise DriveRefused("fresh operator input required")
            self._intent = None
            try:
                current = self._status()
            except (OSError, ValueError) as error:
                raise DriveRefused("chassis interlock unavailable") from error
            if current != intent.status or time.monotonic() - intent.issued_at >= INTENT_AGE:
                raise DriveRefused("chassis interlock changed or operator input expired")
            self._write_guarded(current, {"T": 13, "X": linear, "Z": angular})

    def write_speed_step(
        self, authorized: InterlockStatus, left: float, right: float,
        *, deadline: float, clock: Callable[[], float],
    ) -> None:
        """Refresh a bounded move using its original boot ID and unplug epoch."""
        left, right = protocol.clamp_speed(left), protocol.clamp_speed(right)
        with self._lock:
            current = self._status()
            if current.state != "disconnected" or current != authorized:
                raise DriveRefused("chassis interlock changed")
            if clock() >= deadline:
                raise DriveRefused("wheel command window expired")
            self._write_guarded(current, {"T": protocol.SPEED_CTRL, "L": left, "R": right})

    def _write_guarded(self, status: InterlockStatus, payload: dict) -> None:
        payload = {**payload, "charge_boot_id": status.boot_id, "charge_epoch": status.epoch}
        try:
            reply = self._roundtrip(payload, 1433)
            if reply.get("accepted") is not True:
                raise DriveRefused("controller refused the wheel request")
        except (OSError, DriveRefused) as error:
            self._best_effort_stop()
            raise DriveRefused(f"wheel write refused or unconfirmed: {error}") from error

    def _best_effort_stop(self) -> None:
        try:
            with self._write_lock:
                self._link.write(b"\n")
                wire._send(self._link, threading.Event(), {"T": 13, "X": 0, "Z": 0})
        except OSError:
            log.warning("Could not write rover STOP on the current link")

    def stop_wheels(self) -> None:
        with self._lock:
            self._intent = None
            reply = self._roundtrip({"T": 13, "X": 0, "Z": 0}, 1433)
            if reply.get("accepted") is not True:
                raise DriveRefused("controller did not acknowledge STOP")


def monitor(serial, port: str, stop: threading.Event) -> None:
    """Publish only cable status. This worker emits telemetry queries only."""
    try:
        while not stop.is_set():
            try:
                with wire.open_chassis(serial, port, stop) as link:
                    session = ChargeSession(link, stop)
                    while not stop.is_set():
                        status = session.read_status()
                        live_contracts.write_rover_charge_status(status.state)
                        stop.wait(MONITOR_INTERVAL)
            except InterruptedError:
                return
            except (OSError, ValueError):
                live_contracts.write_rover_charge_status("unavailable")
                stop.wait(PORT_RETRY)
    finally:
        live_contracts.write_rover_charge_status("unavailable")


def public_status() -> dict | None:
    """Public status has no freshness fields that can arm the wire protocol."""
    if not monitor_enabled():
        return None
    state = live_contracts.read_rover_charge_status()
    return {"state": state, "locked": state != "disconnected", "message": MESSAGES[state]}
