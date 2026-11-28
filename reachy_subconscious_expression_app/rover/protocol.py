"""Waveshare General Driver JSON-line protocol: the only write path to the chassis.

One compact JSON object per line, newline-terminated, 115200 8N1. Every byte the
app sends goes through :func:`encode`. It writes only codes in ``ALLOWED_TX``:

* ``T:130`` base feedback (reply ``T:1001``: wheel speeds, attitude, temp, battery)
* ``T:126`` IMU data (reply ``T:1002``)
* ``T:1``   closed-loop wheel speed in m/s, hard-clamped to ``MAX_SPEED_MPS``
* ``T:11``  open-loop PWM, only ever as zero (the stop sequence)

Everything else is refused, including ``T:401`` (which persists "WiFi off" across
reboots), every other radio/config/file/NVS/reboot code, and ``T:136`` (which can
disable the firmware's own stop-on-silence heartbeat). Speed and duration limits
live here, below the tools, so no caller can exceed them.
"""

from __future__ import annotations

import json
import math

# Hard limits. Raising these is a code change, not a setting.
MAX_SPEED_MPS = 0.10
MAX_DURATION_S = 1.0

SPEED_CTRL = 1
PWM_INPUT = 11
IMU_DATA = 126
BASE_FEEDBACK = 130
FB_BASE = 1001
FB_IMU = 1002

ALLOWED_TX = frozenset({SPEED_CTRL, PWM_INPUT, IMU_DATA, BASE_FEEDBACK})
MOTION_CODES = frozenset({SPEED_CTRL, PWM_INPUT})

# Documentation and belt-and-braces: refused even if someone widens ALLOWED_TX.
FORBIDDEN_TX = frozenset(
    {2, 4, 127, 129, 131, 133, 134, 135, 136, 138, 140, 142, 143, 401, 402, 403, 404,
     405, 406, 407, 408, 600, 601, 602, 603, 604, 900}
    | set(range(200, 243))
    | set(range(300, 307))
    | set(range(500, 504))
)

# ESP32 ROM / bootloader banner fragments: the board just reset.
BOOT_MARKERS = ("rst:0x", "ets Jun", "ets Jul", "boot:0x", "configsip:", "ESP-ROM:")


class ForbiddenCommand(ValueError):
    """Raised for anything that is not on the allowlist or is out of shape."""


def _code(cmd) -> int:
    if not isinstance(cmd, dict) or "T" not in cmd:
        raise ForbiddenCommand(f"not a T command: {cmd!r}")
    raw = cmd["T"]
    if isinstance(raw, bool):
        raise ForbiddenCommand("bad T")
    try:
        f = float(raw)
    except (TypeError, ValueError):
        raise ForbiddenCommand("bad T") from None
    if not math.isfinite(f) or f != int(f):
        raise ForbiddenCommand("bad T")
    return int(f)


def clamp_speed(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ForbiddenCommand("wheel speed must be a number")
    v = float(value)
    if not math.isfinite(v):
        raise ForbiddenCommand("wheel speed must be finite")
    return max(-MAX_SPEED_MPS, min(MAX_SPEED_MPS, v))


def clamp_duration(value) -> float:
    """Clamp a requested duration to 0..MAX_DURATION_S. Junk becomes 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    v = float(value)
    if not math.isfinite(v) or v <= 0:
        return 0.0
    return min(v, MAX_DURATION_S)


def encode(cmd) -> bytes:
    """Validate one command and frame it. Raises :class:`ForbiddenCommand`."""
    code = _code(cmd)
    if code in FORBIDDEN_TX or code not in ALLOWED_TX:
        raise ForbiddenCommand(f"T:{code} is not allowed on this link")
    if code == SPEED_CTRL:
        if "L" not in cmd or "R" not in cmd:
            raise ForbiddenCommand("T:1 needs L and R")
        out = {"T": 1, "L": clamp_speed(cmd["L"]), "R": clamp_speed(cmd["R"])}
    elif code == PWM_INPUT:
        if cmd.get("L") != 0 or cmd.get("R") != 0 or isinstance(cmd.get("L"), bool) or isinstance(cmd.get("R"), bool):
            raise ForbiddenCommand("T:11 is only allowed as zero")
        out = {"T": 11, "L": 0, "R": 0}
    else:
        out = {"T": code}
    return (json.dumps(out, separators=(",", ":")) + "\n").encode("ascii")


def decode_line(raw) -> dict | None:
    """Return the JSON object on this line, or None for text, noise and partial lines."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    s = raw.strip().strip("\x00")
    if not (s.startswith("{") and s.endswith("}")):
        return None
    try:
        obj = json.loads(s)
    except ValueError:
        return None
    return obj if isinstance(obj, dict) and "T" in obj else None


def is_boot_banner(raw) -> bool:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", "replace")
    return any(m in raw for m in BOOT_MARKERS)
