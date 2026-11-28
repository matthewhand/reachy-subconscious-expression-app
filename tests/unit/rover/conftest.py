"""Shared fakes for the rover tool tests. Nothing here can touch real hardware."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.rover import protocol


class FakeSerial:
    """Stands in for ``serial.Serial``. Records every write and replays canned lines."""

    def __init__(self) -> None:
        self.writes: list[bytes] = []
        self.rx: list[bytes] = []
        self.is_open = False
        self.closed = False
        self.opened_with: dict = {}
        self.line_log: list[tuple[str, bool]] = []
        self.replies: dict[int, list[bytes]] = {}
        self.fail_write_after: int | None = None
        self._dtr = None
        self._rts = None
        self.port = None
        self.baudrate = None
        self.timeout = None
        self.write_timeout = None
        self.exclusive = None
        self.rtscts = None
        self.dsrdtr = None
        self.xonxoff = None

    @property
    def dtr(self):
        return self._dtr

    @dtr.setter
    def dtr(self, v):
        self._dtr = v
        self.line_log.append(("dtr", v))

    @property
    def rts(self):
        return self._rts

    @rts.setter
    def rts(self, v):
        self._rts = v
        self.line_log.append(("rts", v))

    def open(self):
        self.is_open = True
        self.opened_with = {"port": self.port, "exclusive": self.exclusive}

    def close(self):
        self.is_open = False
        self.closed = True

    def reset_input_buffer(self):
        self.rx.clear()

    def write(self, data: bytes) -> int:
        if self.fail_write_after is not None and len(self.writes) >= self.fail_write_after:
            raise OSError("write failed")
        # Anything written must pass the protocol allowlist. Re-encoding proves it.
        obj = json.loads(data.decode())
        assert data.endswith(b"\n")
        protocol.encode(obj)
        self.writes.append(data)
        code = int(obj["T"])
        for line in self.replies.get(code, []):
            self.rx.append(line)
        return len(data)

    def readline(self) -> bytes:
        if self.rx:
            return self.rx.pop(0)
        return b""

    @property
    def sent(self) -> list[dict]:
        return [json.loads(w) for w in self.writes]

    @property
    def sent_codes(self) -> list[int]:
        return [d["T"] for d in self.sent]


FB_1001 = b'{"T":1001,"L":0.0,"R":0.0,"r":1.5,"p":-0.5,"y":10.0,"temp":31.0,"v":11.8}\n'
FB_1002 = (b'{"T":1002,"r":1.5,"p":-0.5,"y":10.0,"ax":10,"ay":-4,"az":4096,'
           b'"gx":0,"gy":1,"gz":0,"mx":5,"my":6,"mz":7,"temp":31.0}\n')


@pytest.fixture
def fake_serial():
    s = FakeSerial()
    s.replies = {130: [FB_1001], 126: [FB_1002]}
    return s


class Clock:
    """Deterministic monotonic clock whose sleep() advances time."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


@pytest.fixture
def clock():
    return Clock()
