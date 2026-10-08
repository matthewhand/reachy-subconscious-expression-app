"""Tiny client for the Reachy Mini daemon's motor-mode HTTP API.

The daemon (``reachy-mini-daemon``) serves ``GET /api/motors/status`` →
``{"mode": "enabled" | "disabled" | "gravity_compensation"}`` and
``POST /api/motors/set_mode/<mode>`` on the same host:port the SDK uses.

Used by the guardian's sleep-locked boot (verify torque really is off after a
reboot — the daemon energises the motors on start unless launched with
``--no-wake-up-on-start``) and by the WebUI to cross-check the motor-state
file instead of guessing "at rest" when that file is missing or stale.

Knobs:

* ``REACHY_DAEMON_MOTORS_URL`` — base URL override (default
  ``http://localhost:<REACHY_DAEMON_PORT or 8000>``). ``off`` / ``none`` /
  empty disables every call (returns None / False) — the test suite sets it.

Every helper is best-effort, bounded by a short timeout, and never raises.
"""

from __future__ import annotations

import json
import logging
import os
import urllib.request

log = logging.getLogger("daemon_motors")

ENV_URL = "REACHY_DAEMON_MOTORS_URL"
MODE_ENABLED = "enabled"
MODE_DISABLED = "disabled"
MODE_GRAVITY = "gravity_compensation"
_OFF = frozenset({"", "off", "none", "0", "disabled"})


def base_url() -> str | None:
    """Resolved daemon base URL, or None when the client is disabled."""
    raw = os.environ.get(ENV_URL)
    if raw is not None:
        raw = raw.strip()
        if raw.lower() in _OFF:
            return None
        return raw.rstrip("/")
    port = (os.environ.get("REACHY_DAEMON_PORT") or "8000").strip() or "8000"
    return f"http://localhost:{port}"


def motor_mode(timeout_s: float = 1.0) -> str | None:
    """Current daemon motor mode (lower-case string) or None if unknown."""
    base = base_url()
    if base is None:
        return None
    try:
        with urllib.request.urlopen(f"{base}/api/motors/status",
                                    timeout=timeout_s) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
    except Exception:  # noqa: BLE001 — daemon down / restarting / bad JSON
        log.debug("daemon motor status unavailable", exc_info=True)
        return None
    mode = data.get("mode") if isinstance(data, dict) else None
    return str(mode).strip().lower() if mode else None


def set_mode_disabled(timeout_s: float = 3.0) -> bool:
    """Ask the daemon to switch torque off. True iff the call returned 2xx."""
    base = base_url()
    if base is None:
        return False
    try:
        req = urllib.request.Request(f"{base}/api/motors/set_mode/disabled",
                                     data=b"", method="POST")
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            return 200 <= int(getattr(resp, "status", 200)) < 300
    except Exception:  # noqa: BLE001
        log.debug("daemon set_mode/disabled failed", exc_info=True)
        return False


def at_rest_from_mode(mode: str | None) -> bool | None:
    """Map a daemon mode to ``motors_at_rest``: disabled → True, any torque-on
    mode → False, unknown → None."""
    if mode is None:
        return None
    if mode == MODE_DISABLED:
        return True
    if mode in (MODE_ENABLED, MODE_GRAVITY):
        return False
    return None
