"""Rover charge-interlock session and protocol types."""

from __future__ import annotations

import itertools
import logging
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from . import protocol

log = logging.getLogger(__name__)
REPLY_TIMEOUT = 0.4
INTENT_AGE = 0.6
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


def _rc_mod():
    return sys.modules.get("reachy_subconscious_expression_app.integrations.rover_charge")


def _wire_mod():
    rc = _rc_mod()
    if rc is not None and hasattr(rc, "wire"):
        return rc.wire
    from ..integrations import rover_wifi
    return rover_wifi


def _clock():
    rc = _rc_mod()
    if rc is not None and hasattr(rc, "time"):
        return rc.time
    return time


def _reply_timeout() -> float:
    rc = _rc_mod()
    if rc is not None and hasattr(rc, "REPLY_TIMEOUT"):
        return rc.REPLY_TIMEOUT
    return REPLY_TIMEOUT


def _intent_age() -> float:
    rc = _rc_mod()
    if rc is not None and hasattr(rc, "INTENT_AGE"):
        return rc.INTENT_AGE
    return INTENT_AGE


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
        wire = _wire_mod()
        request_id = next(self._ids) % (2**32 - 1) + 1
        with self._write_lock:
            wire._send(self._link, self._stop, {**payload, "request_id": request_id})
        reply = wire._reply(
            self._link, self._stop, reply_type, request_id=request_id, timeout=_reply_timeout(),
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
        clk = _clock()
        intent_age = _intent_age()
        issued_at = clk.monotonic()
        with self._lock:
            self._intent = None
            try:
                status = self._status()
            except (OSError, ValueError) as error:
                raise DriveRefused("chassis interlock unavailable") from error
            if status.state != "disconnected":
                raise DriveRefused(MESSAGES[status.state])
            if clk.monotonic() - issued_at >= intent_age:
                raise DriveRefused("fresh operator input required")
            self._intent = DriveIntent(status, issued_at)
            return self._intent

    def write_velocity(self, intent: DriveIntent, linear: float, angular: float) -> None:
        clk = _clock()
        intent_age = _intent_age()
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
                    or clk.monotonic() - intent.issued_at >= intent_age):
                raise DriveRefused("fresh operator input required")
            self._intent = None
            try:
                current = self._status()
            except (OSError, ValueError) as error:
                raise DriveRefused("chassis interlock unavailable") from error
            if current != intent.status or clk.monotonic() - intent.issued_at >= intent_age:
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
        wire = _wire_mod()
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
