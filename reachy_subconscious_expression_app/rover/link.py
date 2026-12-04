"""USB-serial link to the 6WD chassis ESP32.

Safety properties (each has a test):

* Only a ``/dev/serial/by-id/`` path is accepted, so Reachy's own motor bus
  (``/dev/ttyAMA3``) can never be opened by this module.
* Opening never pulses the ESP32 reset line: DTR and RTS are asserted together
  (no effect), then RTS drops before DTR, ending with both low.
* Stock queries and stops use the allowlist. Moving writes need a matching
  charge-interlock receipt under the original move's unplug epoch.
* ``drive`` is capped at ``MAX_DURATION_S``, re-sends the speed command every
  tick, arms an independent watchdog timer *before* the first motion write, and
  always finishes with the stop sequence, whatever happens.
* A boot banner from the ESP32 (it reset) or ``cancel()`` aborts a drive.
* Stock telemetry remains readable. Stock firmware cannot authorize movement.
"""

from __future__ import annotations

import glob
import os
import threading
import time
from typing import Any, Callable

from ..integrations.rover_charge import ChargeSession, InterlockStatus
from . import protocol as P

BY_ID_DIR = "/dev/serial/by-id"
PORT_ENV = "UGV_ESP32_SERIAL_PORT"  # same variable the startup Wi-Fi helper uses
CH343_PREFIX = "usb-1a86_"
TICK_S = 0.2
WATCHDOG_MARGIN_S = 0.75
MAX_SERIAL_LINE_BYTES = 4096


def validate_port(port: str) -> str:
    prefix = BY_ID_DIR.rstrip("/") + "/"
    if not isinstance(port, str) or not port.startswith(prefix):
        raise ValueError("rover serial port must be a /dev/serial/by-id/ path")
    name = port[len(prefix):]
    if name in {"", ".", ".."} or "/" in name or ".." in name:
        raise ValueError("rover serial port must name one by-id device")
    return port


def resolve_port() -> str | None:
    """Port from UGV_ESP32_SERIAL_PORT, else the single CH343 device. None if unsure."""
    env = os.environ.get(PORT_ENV, "").strip()
    if env:
        return validate_port(env)
    found = sorted(glob.glob(os.path.join(BY_ID_DIR, CH343_PREFIX + "*")))
    return found[0] if len(found) == 1 else None


def _default_factory():
    import serial  # optional dependency (pyserial); imported only when a port is opened
    return serial.Serial()


class _Abort(Exception):
    pass


class RoverLink:
    def __init__(self, port: str | None = None, *,
                 serial_factory: Callable[[], Any] = _default_factory,
                 clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], None] = time.sleep,
                 timer_factory: Callable[..., Any] = threading.Timer,
                 reply_timeout_s: float = 1.0) -> None:
        self._port = validate_port(port) if port is not None else None
        self._factory = serial_factory
        self._clock = clock
        self._sleep = sleep
        self._timer_factory = timer_factory
        self.reply_timeout_s = reply_timeout_s
        self._ser = None
        self._io = threading.Lock()       # one query/drive at a time
        self._wlock = threading.Lock()    # one writer at a time (stop can cut in)
        self._cancel = threading.Event()
        self._frames: dict[int, dict] = {}
        self.resets_seen = 0
        self.last_error: str | None = None

    # ---- port ---------------------------------------------------------------
    def open(self) -> None:
        if self._ser is not None:
            return
        port = self._port or resolve_port()
        if not port:
            raise OSError("no chassis serial port found (set UGV_ESP32_SERIAL_PORT to the by-id path)")
        s = self._factory()
        s.port = port
        s.baudrate = 115200
        s.timeout = 0.05
        s.write_timeout = 0.25
        s.rtscts = False
        s.dsrdtr = False
        s.xonxoff = False
        try:
            s.exclusive = True
        except Exception:
            pass
        s.dtr = True    # equal lines on open: no EN pulse
        s.rts = True
        s.open()
        try:
            s.rts = False   # RTS first, then DTR, so (DTR=0, RTS=1) never occurs
            s.dtr = False
        except Exception:
            try:
                s.close()   # do not leak the descriptor of a half-configured port
            except Exception:
                pass
            raise
        try:
            s.reset_input_buffer()
        except Exception:
            pass
        self._ser = s

    def _ensure_open(self) -> bool:
        try:
            self.open()
            return True
        except Exception as e:
            self.last_error = str(e) or e.__class__.__name__
            self._ser = None
            return False

    def _drop_port(self) -> None:
        """Forget a port that errored so the next query reopens it."""
        s, self._ser = self._ser, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    def close(self) -> None:
        """Stop the wheels (if the port is open) and release the port."""
        s = self._ser
        if s is None:
            return
        try:
            self.stop()
        finally:
            self._ser = None
            try:
                s.close()
            except Exception:
                pass

    # ---- tx / rx ------------------------------------------------------------
    def _write(self, cmd: dict) -> None:
        data = P.encode(cmd)  # raises on anything off the allowlist
        s = self._ser
        if s is None:
            raise OSError("serial port not open")
        with self._wlock:
            if s.write(data) != len(data):
                raise OSError("incomplete serial write")

    def _ingest(self, line) -> dict | None:
        obj = P.decode_line(line)
        if obj is None:
            if P.is_boot_banner(line):
                self.resets_seen += 1
                return {"banner": True}
            return None
        try:
            self._frames[int(obj["T"])] = obj
        except (TypeError, ValueError):
            return None
        return obj

    def _drain(self) -> bool:
        """Read pending bytes. True if a boot banner (reset) was seen."""
        deadline = self._clock() + TICK_S
        for _ in range(64):
            if self._cancel.is_set():
                raise _Abort("cancelled")
            line = self._ser.read_until(size=MAX_SERIAL_LINE_BYTES)
            if self._cancel.is_set():
                raise _Abort("cancelled")
            if not line:
                return False
            got = self._ingest(line)
            if got and got.get("banner"):
                return True
            if self._clock() >= deadline:
                raise _Abort("drain time budget exhausted")
        raise _Abort("drain frame budget exhausted")

    def _query(self, request: int, reply: int) -> dict | None:
        with self._io:
            if not self._ensure_open():
                return None
            try:
                try:
                    self._ser.reset_input_buffer()
                except Exception:
                    pass
                self._write({"T": request})
                deadline = self._clock() + self.reply_timeout_s
                while self._clock() < deadline:
                    # pyserial readline's timeout can restart with each byte.
                    line = self._ser.read_until(size=MAX_SERIAL_LINE_BYTES)
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        break
                    if not line:
                        self._sleep(min(0.02, remaining))
                        continue
                    got = self._ingest(line)
                    if got and not got.get("banner") and int(got["T"]) == reply:
                        self.last_error = None
                        return got
                self.last_error = f"no T:{reply} reply from the chassis"
                return None
            except Exception as e:
                self.last_error = f"serial error: {e}"
                self._drop_port()
                return None

    def feedback(self) -> dict | None:
        """One T:130 query. Read-only. Returns the T:1001 frame or None."""
        return self._query(P.BASE_FEEDBACK, P.FB_BASE)

    def imu(self) -> dict | None:
        """One T:126 query. Read-only. Returns the T:1002 frame or None."""
        return self._query(P.IMU_DATA, P.FB_IMU)

    def extensions(self) -> dict[int, dict]:
        """Frames from the optional custom firmware, if it ever sent any."""
        return {c: dict(f) for c, f in self._frames.items() if 1420 <= c <= 1499}

    # ---- motion -------------------------------------------------------------
    def motion_status(self) -> InterlockStatus | None:
        """Read initial wheel authority for a new operator request."""
        if self._port is None and not os.environ.get(PORT_ENV, "").strip():
            return None
        with self._io:
            self._cancel.clear()
            if not self._ensure_open():
                return None
            charge = ChargeSession(self._ser, threading.Event(), write_lock=self._wlock)
            try:
                status = charge.read_status()
            except (OSError, ValueError) as error:
                self.last_error = str(error)
                return None
            return status if status.state == "disconnected" else None

    def drive(
        self, left: float, right: float, duration: float,
        *, authorized: InterlockStatus | None = None,
    ) -> dict:
        """Run both wheels for at most ``MAX_DURATION_S``, then stop. Never raises."""
        dur = P.clamp_duration(duration)
        if dur <= 0:
            return {"ok": False, "error": "duration must be greater than zero"}
        try:
            sl, sr = P.clamp_speed(left), P.clamp_speed(right)
        except P.ForbiddenCommand as e:
            return {"ok": False, "error": str(e)}
        if self._port is None and not os.environ.get(PORT_ENV, "").strip():
            return {"ok": False, "error": "chassis by-id port must be configured for motion"}
        with self._io:
            if authorized is None:
                self._cancel.clear()
            if self._cancel.is_set():
                return {"ok": False, "error": "cancelled before wheel command"}
            if not self._ensure_open():
                return {"ok": False, "error": self.last_error or "serial port unavailable"}
            charge = ChargeSession(self._ser, self._cancel, write_lock=self._wlock)
            watchdog = self._timer_factory(dur + WATCHDOG_MARGIN_S, self._watchdog_stop)
            try:
                watchdog.daemon = True
            except Exception:
                pass
            watchdog.start()  # armed before the first motion byte
            error = None
            try:
                if self._drain():
                    raise _Abort("ESP32 reset detected; not moving")
                if authorized is None:
                    authorized = charge.read_status()
                if authorized.state != "disconnected":
                    raise _Abort("chassis interlock is locked")
                start = self._clock()
                deadline = start + dur
                for _tick in range(int(dur / TICK_S) + 4):  # hard bound on loop count
                    if self._cancel.is_set():
                        raise _Abort("cancelled")
                    elapsed = self._clock() - start
                    if dur - elapsed < 0.001:
                        break
                    try:
                        charge.write_speed_step(authorized, sl, sr, deadline=deadline, clock=self._clock)
                    except P.ForbiddenCommand:
                        raise
                    except Exception as e:
                        raise _Abort(f"serial write failed: {e}") from e
                    if self._drain():
                        raise _Abort("ESP32 reset detected during the move")
                    self._sleep(min(TICK_S, max(dur - elapsed, 0.0)))
            except _Abort as e:
                error = str(e)
            except Exception as e:
                error = f"{e.__class__.__name__}: {e}"
            finally:
                try:
                    watchdog.cancel()
                finally:
                    stopped = self._stop_quietly()
            if error is None and not stopped:
                error = "move finished but the stop could not be confirmed"
            if error:
                self.last_error = error
                return {"ok": False, "error": error, "stopped": stopped}
            return {"ok": True, "speed_l": sl, "speed_r": sr, "duration_s": dur, "stopped": stopped}

    def cancel(self) -> None:
        """Ask a running drive to stop at its next tick."""
        self._cancel.set()

    def stop(self) -> bool:
        """PWM zero, then speed zero twice (the last leaves the firmware in speed mode).

        Never raises. True when every line was written. If the port is not open
        nothing can be moving from here, so there is nothing to send.
        """
        if self._ser is None:
            return True
        ok = True
        for cmd in ({"T": P.PWM_INPUT, "L": 0, "R": 0},
                    {"T": P.SPEED_CTRL, "L": 0.0, "R": 0.0},
                    {"T": P.SPEED_CTRL, "L": 0.0, "R": 0.0}):
            try:
                self._write(cmd)
            except Exception as e:
                ok = False
                self.last_error = f"stop write failed: {e}"
        return ok

    def _watchdog_stop(self) -> None:
        self.cancel()
        self._stop_quietly()

    def _stop_quietly(self) -> bool:
        try:
            return self.stop()
        except Exception:
            return False

    def health(self) -> dict:
        return {"open": self._ser is not None, "resets_seen": self.resets_seen,
                "last_error": self.last_error}
