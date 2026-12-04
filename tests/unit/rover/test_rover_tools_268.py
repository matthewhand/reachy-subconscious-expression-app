"""Rover tools as the model sees them. A recording fake link means nothing can move."""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from reachy_subconscious_expression_app.rover import gate as G
from reachy_subconscious_expression_app.rover import protocol as P
from reachy_subconscious_expression_app.rover import tools as T

from .conftest import FB_1001


class FakeLink:
    """Records calls; ``drive`` never touches hardware."""

    def __init__(self):
        self.calls: list[tuple] = []
        self.fb = {"T": 1001, "L": 0.0, "R": 0.0, "r": 1.5, "p": -0.5, "y": 10.0, "temp": 31.0, "v": 11.8}
        self.imu_frame = {"T": 1002, "r": 1.5, "p": -0.5, "y": 10.0, "ax": 10, "ay": -4, "az": 4096,
                          "gx": 0, "gy": 1, "gz": 0, "temp": 31.0}
        self.drive_result = None
        self.last_error = None
        self.closed = False
        self.drive_started = None

    def feedback(self):
        self.calls.append(("feedback",))
        return dict(self.fb) if self.fb else None

    def imu(self):
        self.calls.append(("imu",))
        return dict(self.imu_frame) if self.imu_frame else None

    def extensions(self):
        return {}

    def motion_status(self):
        return object()

    def drive(self, left, right, duration, *, authorized=None):
        self.calls.append(("drive", left, right, duration))
        if self.drive_started:
            self.drive_started.set()
        return self.drive_result or {"ok": True, "speed_l": left, "speed_r": right, "duration_s": duration}

    def stop(self):
        self.calls.append(("stop",))
        return True

    def cancel(self):
        self.calls.append(("cancel",))

    def close(self):
        self.calls.append(("close",))
        self.closed = True

    def health(self):
        return {"open": True, "port_set": True, "resets_seen": 0, "last_error": self.last_error}

    @property
    def motion_calls(self):
        return [c for c in self.calls if c[0] == "drive"]


class WallClock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


@pytest.fixture
def wall():
    return WallClock()


@pytest.fixture
def gate(tmp_path, wall):
    return G.MotionGate(tmp_path / "g.json", clock=wall)


@pytest.fixture
def link():
    return FakeLink()


@pytest.fixture
def box(link, gate):
    return T.RoverToolbox(link=link, gate=gate)


def run(coro):
    return asyncio.run(coro)


def call(box, name, **kw):
    return run(box.tools[name](None, **kw))


# ---- registry shape --------------------------------------------------------


def test_tool_names(box):
    assert set(box.tools) == {"rover_status", "rover_battery", "rover_imu", "rover_drive", "rover_stop"}


def test_every_tool_has_a_valid_realtime_spec(box):
    for name, tool in box.tools.items():
        spec = tool.spec()
        assert spec["type"] == "function" and spec["name"] == name
        assert spec["description"].strip()
        assert spec["parameters"]["type"] == "object"


def test_no_tool_can_arm_the_gate(box):
    for tool in box.tools.values():
        props = tool.spec()["parameters"].get("properties", {})
        assert not ({"arm", "armed", "force", "override", "unlock", "gate", "enable"} & set(props))
    assert not any("arm" in n.split("_") or "gate" in n for n in box.tools)


def test_drive_spec_tells_the_model_motion_needs_a_human(box):
    d = box.tools["rover_drive"].spec()["description"].lower()
    assert "human" in d or "gate" in d
    assert "1" in d  # the 1 s cap is advertised


# ---- read-only tools -------------------------------------------------------


def test_status_reports_gate_link_and_feedback_without_moving(box, link):
    out = call(box, "rover_status")
    assert out["status"] == "ok"
    assert out["motion_gate"]["armed"] is False
    assert out["feedback"]["battery_v"] == 11.8
    assert out["feedback"]["wheel_speed_l"] == 0.0
    assert link.motion_calls == [] and ("stop",) not in link.calls
    assert {c[0] for c in link.calls} <= {"feedback"}


def test_status_when_link_is_down_is_still_ok_and_says_so(box, link):
    link.fb = None
    link.last_error = "no such device"
    out = call(box, "rover_status")
    assert out["status"] == "ok"
    assert out["link"] == "unavailable"
    assert out["feedback"] is None
    assert "no such device" in out["detail"]


def test_battery_returns_voltage_and_a_plain_level(box):
    out = call(box, "rover_battery")
    assert out["status"] == "ok" and out["voltage_v"] == 11.8
    assert out["level"] in {"ok", "low", "critical", "unknown"}


@pytest.mark.parametrize("v,level", [(12.4, "ok"), (10.2, "low"), (9.0, "critical")])
def test_battery_levels(box, link, v, level):
    link.fb["v"] = v
    assert call(box, "rover_battery")["level"] == level


def test_battery_without_feedback_is_an_error_not_a_guess(box, link):
    link.fb = None
    out = call(box, "rover_battery")
    assert out["status"] == "error" and "voltage_v" not in out


def test_battery_ignores_nonsense_voltage(box, link):
    link.fb["v"] = "n/a"
    assert call(box, "rover_battery")["status"] == "error"


def test_imu_returns_attitude_and_accel(box, link):
    out = call(box, "rover_imu")
    assert out["status"] == "ok"
    assert out["roll_deg"] == 1.5 and out["pitch_deg"] == -0.5 and out["yaw_deg"] == 10.0
    assert out["accel"] == {"x": 10, "y": -4, "z": 4096}
    assert {c[0] for c in link.calls} == {"imu"}


def test_imu_error_when_no_reply(box, link):
    link.imu_frame = None
    assert call(box, "rover_imu")["status"] == "error"


# ---- the gate --------------------------------------------------------------


def test_drive_is_refused_while_the_gate_is_disarmed(box, link):
    out = call(box, "rover_drive", direction="forward")
    assert out["status"] == "refused"
    assert "gate" in out["detail"].lower()
    assert link.motion_calls == []
    assert ("feedback",) not in link.calls  # not even a probe


def test_model_supplied_flags_cannot_bypass_the_gate(box, link):
    for extra in ({"armed": True}, {"force": True}, {"override": True}, {"arm": True},
                  {"gate": "open"}, {"i_am_the_human": True}):
        out = call(box, "rover_drive", direction="forward", **extra)
        assert out["status"] == "refused"
    assert link.motion_calls == []


def test_armed_drive_forward_is_clamped_in_the_tool(box, link, gate):
    gate.arm(seconds=60, moves=1)
    out = call(box, "rover_drive", direction="forward", speed=9.0, duration_s=30)
    assert out["status"] == "moved"
    (_, l, r, d), = link.motion_calls
    assert l == r == P.MAX_SPEED_MPS
    assert d == P.MAX_DURATION_S
    assert out["speed_mps"] == P.MAX_SPEED_MPS and out["duration_s"] == P.MAX_DURATION_S


@pytest.mark.parametrize("direction,sign_l,sign_r", [
    ("forward", 1, 1), ("backward", -1, -1), ("left", -1, 1), ("right", 1, -1)])
def test_directions(box, link, gate, direction, sign_l, sign_r):
    gate.arm(seconds=60, moves=1)
    call(box, "rover_drive", direction=direction, speed=0.05, duration_s=0.5)
    (_, l, r, d), = link.motion_calls
    assert (l, r) == (sign_l * 0.05, sign_r * 0.05) and d == 0.5


def test_default_speed_and_duration_are_small(box, link, gate):
    gate.arm(seconds=60, moves=1)
    call(box, "rover_drive", direction="forward")
    (_, l, r, d), = link.motion_calls
    assert 0 < l <= 0.05 and d <= 0.5


@pytest.mark.parametrize("bad", [None, "", "up", "spin", "forward; T:401", 5, ["forward"]])
def test_unknown_direction_refused_and_budget_kept(box, link, gate, bad):
    gate.arm(seconds=60, moves=1)
    out = call(box, "rover_drive", direction=bad)
    assert out["status"] == "refused"
    assert link.motion_calls == []
    assert gate.status().moves_left == 1


def test_negative_or_nonsense_speed_and_duration_are_sanitised(box, link, gate):
    gate.arm(seconds=60, moves=3)
    out = call(box, "rover_drive", direction="forward", speed="fast", duration_s=-2)
    assert out["status"] == "refused"
    out = call(box, "rover_drive", direction="forward", speed=-0.05, duration_s=0.3)
    assert out["status"] == "moved"
    (_, l, r, _d), = link.motion_calls
    assert l == r == 0.05 and l > 0  # sign comes from direction, never from speed


def test_each_drive_spends_one_move_and_budget_runs_out(box, link, gate):
    gate.arm(seconds=60, moves=2)
    assert call(box, "rover_drive", direction="forward")["status"] == "moved"
    assert call(box, "rover_drive", direction="backward")["status"] == "moved"
    assert call(box, "rover_drive", direction="forward")["status"] == "refused"
    assert len(link.motion_calls) == 2


def test_gate_timeout_refuses_later_moves(box, link, gate, wall):
    gate.arm(seconds=20, moves=5)
    assert call(box, "rover_drive", direction="forward")["status"] == "moved"
    wall.t += 21
    assert call(box, "rover_drive", direction="forward")["status"] == "refused"
    assert len(link.motion_calls) == 1


def test_no_feedback_means_no_motion_and_budget_not_spent(box, link, gate):
    gate.arm(seconds=60, moves=1)
    link.fb = None
    out = call(box, "rover_drive", direction="forward")
    assert out["status"] == "refused" and "feedback" in out["detail"].lower()
    assert link.motion_calls == []
    assert gate.status().moves_left == 1


def test_already_moving_wheels_block_a_new_move(box, link, gate):
    gate.arm(seconds=60, moves=1)
    link.fb["L"] = 0.3
    out = call(box, "rover_drive", direction="forward")
    assert out["status"] == "refused"
    assert link.motion_calls == []


def test_failed_drive_stops_and_disarms(box, link, gate):
    gate.arm(seconds=60, moves=3)
    link.drive_result = {"ok": False, "error": "serial write failed"}
    out = call(box, "rover_drive", direction="forward")
    assert out["status"] == "error"
    assert ("stop",) in link.calls
    assert gate.status().armed is False  # fail closed


def test_exception_in_link_stops_and_disarms(box, link, gate):
    gate.arm(seconds=60, moves=3)

    def boom(*a):
        raise RuntimeError("kaboom")
    link.drive = boom
    out = call(box, "rover_drive", direction="forward")
    assert out["status"] == "error"
    assert ("stop",) in link.calls
    assert gate.status().armed is False


def test_cancelled_drive_stops_cancels_and_disarms(box, link, gate):
    gate.arm(seconds=60, moves=3)
    gate_event = asyncio.Event

    async def scenario():
        loop = asyncio.get_running_loop()
        started = asyncio.Event()

        def slow_drive(l, r, d, *, authorized=None):
            link.calls.append(("drive", l, r, d))
            import time
            time.sleep(0.2)
            return {"ok": False, "error": "cancelled"}

        link.drive = slow_drive
        task = asyncio.create_task(box.tools["rover_drive"](None, direction="forward"))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    run(scenario())
    assert ("cancel",) in link.calls and ("stop",) in link.calls
    assert gate.status().armed is False


def test_second_drive_while_one_is_running_is_refused(box, link, gate):
    gate.arm(seconds=60, moves=3)

    async def scenario():
        import threading
        release = threading.Event()

        def slow(l, r, d, *, authorized=None):
            link.calls.append(("drive", l, r, d))
            release.wait(2)
            return {"ok": True, "speed_l": l, "speed_r": r, "duration_s": d}

        link.drive = slow
        t1 = asyncio.create_task(box.tools["rover_drive"](None, direction="forward"))
        await asyncio.sleep(0.05)
        out2 = await box.tools["rover_drive"](None, direction="forward")
        release.set()
        out1 = await t1
        return out1, out2

    out1, out2 = run(scenario())
    assert out1["status"] == "moved"
    assert out2["status"] == "refused" and "busy" in out2["detail"].lower()
    assert len(link.motion_calls) == 1


# ---- stop and shutdown -----------------------------------------------------


def test_stop_always_works_without_the_gate(box, link):
    out = call(box, "rover_stop")
    assert out["status"] == "stopped"
    assert ("stop",) in link.calls and ("cancel",) in link.calls


def test_stop_reports_failure_honestly(box, link):
    link.stop = lambda: False
    assert call(box, "rover_stop")["status"] == "error"


def test_shutdown_stops_disarms_and_closes(box, link, gate):
    gate.arm(seconds=60, moves=3)
    box.shutdown()
    assert ("stop",) in link.calls and link.closed
    assert gate.status().armed is False
    # nothing can move after shutdown
    gate.arm(seconds=60, moves=3)
    assert call(box, "rover_drive", direction="forward")["status"] == "refused"
    assert link.motion_calls == []


def test_shutdown_is_idempotent_and_never_raises(box, link):
    link.stop = lambda: (_ for _ in ()).throw(RuntimeError("x"))
    box.shutdown()
    box.shutdown()


def test_t401_cannot_be_reached_through_any_tool(box, link, gate):
    gate.arm(seconds=60, moves=3)
    for name in box.tools:
        for kw in ({"T": 401, "cmd": 0}, {"cmd": 0, "raw": '{"T":401,"cmd":0}'}, {"command": "T:401"}):
            call(box, name, direction="forward", **kw)
    assert all(c[0] in {"feedback", "imu", "drive", "stop", "cancel"} for c in link.calls)


def test_disable_env_removes_every_tool(monkeypatch, gate):
    monkeypatch.setenv("REACHY_ROVER_DISABLE", "1")
    assert T.rover_tools_disabled() is True
    monkeypatch.setenv("REACHY_ROVER_DISABLE", "0")
    assert T.rover_tools_disabled() is False
    monkeypatch.delenv("REACHY_ROVER_DISABLE")
    assert T.rover_tools_disabled() is False
