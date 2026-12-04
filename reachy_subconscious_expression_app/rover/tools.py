"""Rover tools for the conv/voice model: read-only queries plus gated, slow, short moves.

Tools: ``rover_status``, ``rover_battery``, ``rover_imu`` (read-only),
``rover_drive`` (needs the human-armed motion gate), ``rover_stop`` (always allowed).

Nothing here can arm the gate. ``rover_drive`` checks the gate, then fresh chassis
feedback, then spends one move from the grant, and only then hands the clamped
command to the link. Any failure, cancellation or session end sends a stop and
disarms the gate (fail closed).
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import threading
from typing import Any, Callable, Dict, Optional

from . import protocol as P
from .gate import MotionGate
from .link import RoverLink

log = logging.getLogger("rover.tools")

DISABLE_ENV = "REACHY_ROVER_DISABLE"
DEFAULT_SPEED_MPS = 0.05
DEFAULT_DURATION_S = 0.5
MOVING_THRESHOLD_MPS = 0.02
BATTERY_OK_V = 10.8
BATTERY_LOW_V = 9.6

DIRECTIONS = {  # (left sign, right sign): a hoverboard-style differential drive
    "forward": (1, 1),
    "backward": (-1, -1),
    "left": (-1, 1),
    "right": (1, -1),
}


def rover_tools_disabled() -> bool:
    return os.environ.get(DISABLE_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _num(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    return f if math.isfinite(f) else None


class _Tool:
    """Conv-compatible tool: async ``__call__(deps, **kwargs)`` plus ``spec()``."""

    def __init__(self, name: str, description: str, properties: Dict[str, Any],
                 required: list[str], handler: Callable[..., Any]) -> None:
        self.name = name
        self.description = description
        self.parameters_schema = {"type": "object", "properties": properties, "required": required}
        self._handler = handler

    def spec(self) -> Dict[str, Any]:
        return {"type": "function", "name": self.name, "description": self.description,
                "parameters": self.parameters_schema}

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        try:
            return await self._handler(**kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s failed", self.name)
            return {"status": "error", "detail": "the rover tool failed unexpectedly"}


class RoverToolbox:
    def __init__(self, link: RoverLink | None = None, gate: MotionGate | None = None) -> None:
        self._link = link if link is not None else RoverLink()
        self._gate = gate if gate is not None else MotionGate()
        self._busy = threading.Lock()
        self._closed = False
        self.tools: Dict[str, _Tool] = {t.name: t for t in self._build()}

    # ---- tool definitions -----------------------------------------------------
    def _build(self) -> list[_Tool]:
        return [
            _Tool(
                "rover_status",
                "Read-only. Report the wheeled base's link state, whether the human-armed motion "
                "gate is open, and its latest battery, wheel-speed and tilt readings. Never moves "
                "anything. Use for 'how is the rover', 'can you drive', 'is the gate armed'.",
                {}, [], self._status),
            _Tool(
                "rover_battery",
                "Read-only. Read the base's battery voltage and say whether it is ok, low or "
                "critical. Never moves anything.",
                {}, [], self._battery),
            _Tool(
                "rover_imu",
                "Read-only. Read the base's IMU: roll, pitch, yaw, acceleration and temperature. "
                "Never moves anything.",
                {}, [], self._imu),
            _Tool(
                "rover_drive",
                "Move the wheeled base a short, slow step. Only works while a human has armed the "
                "motion gate (the model cannot arm it); otherwise it is refused, so tell the user a "
                "human has to arm it. Speed is capped at 0.10 m/s and each step lasts at most 1 s. "
                "Each call spends one move from the human's grant. Direction is forward, backward, "
                "left or right (left/right turn on the spot).",
                {"direction": {"type": "string", "enum": list(DIRECTIONS),
                               "description": "forward, backward, left or right."},
                 "speed": {"type": "number",
                           "description": "Wheel speed in m/s, 0 to 0.10. Default 0.05."},
                 "duration_s": {"type": "number",
                                "description": "Seconds to move, 0 to 1. Default 0.5."}},
                ["direction"], self._drive),
            _Tool(
                "rover_stop",
                "Stop the wheeled base immediately. Always allowed. Use for stop, halt, freeze, "
                "or whenever anything looks wrong.",
                {}, [], self._stop),
        ]

    # ---- read-only ------------------------------------------------------------
    async def _fetch(self, kind: str) -> Optional[dict]:
        fn = self._link.feedback if kind == "feedback" else self._link.imu
        return await asyncio.to_thread(fn)

    @staticmethod
    def _summarise(fb: dict) -> dict:
        return {"battery_v": _num(fb.get("v")), "wheel_speed_l": _num(fb.get("L")),
                "wheel_speed_r": _num(fb.get("R")), "roll_deg": _num(fb.get("r")),
                "pitch_deg": _num(fb.get("p")), "yaw_deg": _num(fb.get("y")),
                "temp_c": _num(fb.get("temp"))}

    async def _status(self, **_ignored) -> dict:
        fb = await self._fetch("feedback")
        out: dict = {"status": "ok", "motion_gate": self._gate.status().as_dict()}
        if fb is None:
            err = (self._link.health().get("last_error") or "no reply from the chassis")
            out.update(link="unavailable", feedback=None, detail=f"Rover link unavailable: {err}")
        else:
            out.update(link="up", feedback=self._summarise(fb))
        ext = self._link.extensions()
        if ext:
            out["custom_firmware_frames"] = sorted(ext)
        return out

    async def _battery(self, **_ignored) -> dict:
        fb = await self._fetch("feedback")
        v = _num(fb.get("v")) if fb else None
        if v is None:
            return {"status": "error", "detail": "Could not read the battery voltage from the chassis."}
        level = "ok" if v >= BATTERY_OK_V else "low" if v >= BATTERY_LOW_V else "critical"
        return {"status": "ok", "voltage_v": v, "level": level}

    async def _imu(self, **_ignored) -> dict:
        f = await self._fetch("imu")
        if not f:
            return {"status": "error", "detail": "Could not read the IMU from the chassis."}
        return {"status": "ok", "roll_deg": _num(f.get("r")), "pitch_deg": _num(f.get("p")),
                "yaw_deg": _num(f.get("y")),
                "accel": {"x": _num(f.get("ax")), "y": _num(f.get("ay")), "z": _num(f.get("az"))},
                "temp_c": _num(f.get("temp"))}

    # ---- motion ---------------------------------------------------------------
    @staticmethod
    def _refuse(detail: str) -> dict:
        return {"status": "refused", "detail": detail}

    async def _drive(self, direction: Any = None, speed: Any = None, duration_s: Any = None, **_ignored) -> dict:
        # Unknown extra arguments (armed, force, ...) are ignored by design.
        if self._closed:
            return self._refuse("The rover tools are shut down for this session.")
        if not isinstance(direction, str) or direction.strip().lower() not in DIRECTIONS:
            return self._refuse("Direction must be forward, backward, left or right.")
        sign_l, sign_r = DIRECTIONS[direction.strip().lower()]
        spd = DEFAULT_SPEED_MPS if speed is None else _num(speed)
        dur = DEFAULT_DURATION_S if duration_s is None else _num(duration_s)
        if spd is None or dur is None or dur <= 0:
            return self._refuse("Speed and duration must be numbers, and duration above zero.")
        spd = min(abs(spd), P.MAX_SPEED_MPS)
        dur = P.clamp_duration(dur)
        if dur <= 0:
            return self._refuse("Duration must be above zero.")

        if not self._gate.status().armed:
            log.warning("rover_drive refused: motion gate disarmed")
            return self._refuse("The motion gate is disarmed. A human has to arm it before the rover can move.")
        if not self._busy.acquire(blocking=False):
            return self._refuse("The rover is busy with another move.")
        released = False

        def _release() -> None:
            self._busy.release()

        try:
            authorized = await asyncio.to_thread(self._link.motion_status)
            if authorized is None:
                return self._refuse("The charging interlock is locked or unavailable.")
            fb = await self._fetch("feedback")
            wl = _num(fb.get("L")) if fb else None
            wr = _num(fb.get("R")) if fb else None
            if wl is None or wr is None:
                return self._refuse("No fresh feedback from the chassis, so I will not move.")
            if abs(wl) > MOVING_THRESHOLD_MPS or abs(wr) > MOVING_THRESHOLD_MPS:
                return self._refuse("The wheels already report movement, so I will not start another move.")
            if not self._gate.consume_move():
                return self._refuse("The motion gate has timed out or is out of moves. A human has to arm it again.")
            log.warning("rover_drive: %s %.2f m/s for %.2f s", direction, spd, dur)
            loop = asyncio.get_running_loop()

            def _run() -> dict:
                try:
                    return self._link.drive(sign_l * spd, sign_r * spd, dur, authorized=authorized)
                finally:
                    _release()

            released = True  # the worker thread now owns the busy lock
            try:
                res = await loop.run_in_executor(None, _run)
            except asyncio.CancelledError:
                self._abort_motion()
                raise
            except Exception:
                log.exception("rover drive raised")
                self._abort_motion()
                return {"status": "error", "detail": "The move failed; the rover was stopped and the gate disarmed."}
            if not res.get("ok"):
                self._abort_motion()
                return {"status": "error",
                        "detail": f"The move did not complete ({res.get('error', 'unknown error')}). "
                                  "The rover was stopped and the gate disarmed."}
            return {"status": "moved", "direction": direction.strip().lower(),
                    "speed_mps": abs(_num(res.get("speed_l")) or spd),
                    "duration_s": res.get("duration_s", dur), "stopped": True,
                    "moves_left": self._gate.status().moves_left}
        finally:
            if not released:
                _release()

    def _abort_motion(self) -> None:
        """Fail closed: cancel, stop, disarm. Never raises."""
        for fn in (self._link.cancel, self._link.stop, self._gate.disarm):
            try:
                fn()
            except Exception:
                log.exception("rover abort step failed")

    async def _stop(self, **_ignored) -> dict:
        try:
            self._link.cancel()
        except Exception:
            log.exception("rover cancel failed")
        ok = await asyncio.to_thread(self._link.stop)
        if ok:
            return {"status": "stopped", "detail": "Stop sent to the rover."}
        return {"status": "error", "detail": "I could not confirm the stop. Check the rover now."}

    # ---- session end ------------------------------------------------------------
    def shutdown(self) -> None:
        """Stop, disarm and release the port. Idempotent, never raises."""
        self._closed = True
        for fn in (self._link.cancel, self._link.stop, self._gate.disarm, self._link.close):
            try:
                fn()
            except Exception:
                log.exception("rover shutdown step failed")
