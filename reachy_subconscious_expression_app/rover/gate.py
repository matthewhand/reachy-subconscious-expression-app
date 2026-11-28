"""Motion gate for the rover tools. Disabled by default; only a human can arm it.

The gate is a small private JSON file (``rover_gate`` in the ephemeral path
registry, so it lives on tmpfs and a reboot disarms it). A person arms it from a
terminal::

    python -m reachy_subconscious_expression_app.rover.gate arm 60 --moves 3
    python -m reachy_subconscious_expression_app.rover.gate status
    python -m reachy_subconscious_expression_app.rover.gate disarm

Properties:

* Disarmed unless the file exists, parses, is owned by this user, is a regular
  file (no symlinks) and passes sanity limits. Anything odd means disarmed.
* A grant has a short window (``MAX_ARM_SECONDS``) and a small move budget
  (``MAX_MOVES``). Both are clamped when arming and re-checked when reading, so
  a hand-edited file cannot widen them.
* ``arm`` needs a real terminal (a human at a keyboard). The model's tools only
  ever call ``status``, ``consume_move`` and ``disarm``; they never import or
  call ``arm`` (a test enforces this). The setting is deliberately not in
  user_settings, which the voice settings tool can write.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..core import ephemeral_paths

MAX_ARM_SECONDS = 120.0
MAX_MOVES = 10
DEFAULT_ARM_SECONDS = 60.0
DEFAULT_MOVES = 3
CLOCK_SKEW_S = 5.0
NONTTY_ENV = "REACHY_ROVER_ARM_ALLOW_NONTTY"


@dataclass(frozen=True)
class GateStatus:
    armed: bool
    seconds_left: float = 0.0
    moves_left: int = 0
    reason: str = "disarmed"

    def as_dict(self) -> dict:
        return {"armed": self.armed, "seconds_left": round(self.seconds_left, 1),
                "moves_left": self.moves_left, "reason": self.reason}


_DISARMED = GateStatus(False)


class MotionGate:
    def __init__(self, path: str | os.PathLike | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path) if path is not None else ephemeral_paths.path_for("rover_gate")
        self._clock = clock

    # ---- reading ------------------------------------------------------------
    def _read_state(self) -> dict | None:
        try:
            fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW)
        except OSError:
            return None
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != os.geteuid():
                return None
            raw = os.read(fd, 4096)
        finally:
            os.close(fd)
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    def _evaluate(self, data: dict | None) -> GateStatus:
        if not data:
            return _DISARMED
        try:
            armed_at = float(data["armed_at"])
            armed_until = float(data["armed_until"])
            moves = int(data["moves_left"])
        except (KeyError, TypeError, ValueError, OverflowError):
            return _DISARMED
        if not all(math.isfinite(x) for x in (armed_at, armed_until)):
            return GateStatus(False, reason="bad grant")
        now = self._clock()
        if armed_at > now + CLOCK_SKEW_S:
            return GateStatus(False, reason="grant is from the future")
        if armed_until - armed_at > MAX_ARM_SECONDS + CLOCK_SKEW_S or moves > MAX_MOVES:
            return GateStatus(False, reason="grant exceeds limits")
        if moves <= 0:
            return GateStatus(False, reason="no moves left")
        if now >= armed_until:
            return GateStatus(False, reason="timed out")
        return GateStatus(True, armed_until - now, moves, "armed")

    def status(self) -> GateStatus:
        return self._evaluate(self._read_state())

    # ---- spending and clearing (safe for the model's tools) ------------------
    def consume_move(self) -> bool:
        """Atomically spend one move. False when disarmed, expired or empty."""
        with self._locked():
            data = self._read_state()
            st = self._evaluate(data)
            if not st.armed:
                return False
            data["moves_left"] = st.moves_left - 1
            self._write_state(data)
            return True

    def disarm(self) -> None:
        with self._locked():
            try:
                os.unlink(self.path)
            except FileNotFoundError:
                pass
            except OSError:
                try:
                    self._write_state({"armed_at": 0, "armed_until": 0, "moves_left": 0, "armed_by": "disarm"})
                except OSError:
                    pass

    # ---- arming (humans only) -------------------------------------------------
    def arm(self, seconds: float = DEFAULT_ARM_SECONDS, moves: int = DEFAULT_MOVES, by: str = "cli") -> GateStatus:
        try:
            seconds = float(seconds)
            moves = int(moves)
        except (TypeError, ValueError):
            raise ValueError("seconds and moves must be numbers") from None
        if not math.isfinite(seconds) or seconds <= 0 or moves <= 0:
            raise ValueError("seconds and moves must be positive")
        seconds = min(seconds, MAX_ARM_SECONDS)
        moves = min(moves, MAX_MOVES)
        now = self._clock()
        with self._locked():
            self._write_state({"armed_at": now, "armed_until": now + seconds,
                               "moves_left": moves, "armed_by": by})
        return self.status()

    # ---- file plumbing -------------------------------------------------------
    def _write_state(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + f".{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            try:
                os.write(fd, json.dumps(data).encode())
            finally:
                os.close(fd)
            os.replace(tmp, self.path)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def _locked(self):
        return _FileLock(self.path.with_name(self.path.name + ".lock"))


class _FileLock:
    def __init__(self, path: Path) -> None:
        self._path = path
        self._fd = None

    def __enter__(self):
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._fd = os.open(self._path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(self._fd, fcntl.LOCK_EX)
        return self

    def __exit__(self, *exc):
        try:
            fcntl.flock(self._fd, fcntl.LOCK_UN)
        finally:
            os.close(self._fd)


# ---- command line (the human's switch) -------------------------------------------


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="rover.gate", description="Arm or disarm the rover motion gate.")
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("arm", help="allow short, slow moves for a short window")
    a.add_argument("seconds", type=float, nargs="?", default=DEFAULT_ARM_SECONDS)
    a.add_argument("--moves", type=int, default=DEFAULT_MOVES)
    sub.add_parser("disarm")
    sub.add_parser("status")
    args = p.parse_args(argv)
    gate = MotionGate()
    if args.cmd == "arm":
        if not sys.stdin.isatty() and os.environ.get(NONTTY_ENV) != "1":
            print("refusing to arm: this needs a person at a terminal (use ssh -t)", file=sys.stderr)
            return 2
        try:
            st = gate.arm(args.seconds, args.moves)
        except ValueError as e:
            print(f"cannot arm: {e}", file=sys.stderr)
            return 2
        print(f"ARMED for {st.seconds_left:.0f}s, {st.moves_left} move(s), "
              f"speed <= 0.10 m/s, <= 1 s each. Disarm: python -m {__spec__.name} disarm")
    elif args.cmd == "disarm":
        gate.disarm()
        print("disarmed")
    else:
        st = gate.status()
        print(("ARMED " if st.armed else "disarmed ") + json.dumps(st.as_dict()))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
