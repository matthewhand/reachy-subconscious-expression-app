"""Charge-aware rover UART adapter and optional read-only monitor."""

from __future__ import annotations

import logging
import os
import threading
import time  # noqa: F401 - re-exported/monkeypatched in tests

from ..core import live_contracts
from ..rover.charge_session import (  # noqa: F401
    INTENT_AGE,
    MESSAGES,
    REPLY_TIMEOUT,
    ChargeSession,
    DriveIntent,
    DriveRefused,
    InterlockStatus,
    _word,
    decode_status,
)
from . import rover_wifi as wire

log = logging.getLogger(__name__)
MONITOR_INTERVAL = 0.4
PORT_RETRY = 2.0


def monitor_enabled() -> bool:
    return os.environ.get("UGV_ESP32_CHARGE_MONITOR", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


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
