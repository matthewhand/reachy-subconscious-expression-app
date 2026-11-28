"""The motion gate: disabled by default, human-armed out of band, short-lived."""

from __future__ import annotations

import ast
import inspect
import json
import os
import stat
import subprocess
import sys

import pytest

from reachy_subconscious_expression_app.rover import gate as G


class WallClock:
    def __init__(self, t=1_800_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


@pytest.fixture
def wall():
    return WallClock()


@pytest.fixture
def gate(tmp_path, wall):
    return G.MotionGate(tmp_path / "gate.json", clock=wall)


def test_disarmed_by_default(gate):
    st = gate.status()
    assert st.armed is False
    assert st.moves_left == 0
    assert gate.consume_move() is False


def test_arm_then_status(gate):
    gate.arm(seconds=30, moves=2)
    st = gate.status()
    assert st.armed and st.moves_left == 2
    assert 29 <= st.seconds_left <= 30


def test_each_move_consumes_budget_then_disarms(gate):
    gate.arm(seconds=30, moves=2)
    assert gate.consume_move() is True
    assert gate.consume_move() is True
    assert gate.consume_move() is False
    assert gate.status().armed is False


def test_auto_disarms_after_timeout(gate, wall):
    gate.arm(seconds=30, moves=5)
    wall.t += 29
    assert gate.status().armed
    wall.t += 2
    assert gate.status().armed is False
    assert gate.consume_move() is False


def test_arm_is_clamped_to_short_window_and_small_budget(gate):
    gate.arm(seconds=86_400, moves=10_000)
    st = gate.status()
    assert st.seconds_left <= G.MAX_ARM_SECONDS
    assert st.moves_left <= G.MAX_MOVES
    assert G.MAX_ARM_SECONDS <= 120
    assert G.MAX_MOVES <= 10


def test_arm_rejects_nonsense(gate):
    for kw in ({"seconds": 0}, {"seconds": -5}, {"moves": 0}, {"seconds": float("nan")}):
        with pytest.raises(ValueError):
            gate.arm(**{"seconds": 30, "moves": 1, **kw})
    assert gate.status().armed is False


def test_disarm(gate):
    gate.arm(seconds=30, moves=2)
    gate.disarm()
    assert gate.status().armed is False
    gate.disarm()  # idempotent


def test_corrupt_or_odd_files_mean_disarmed(tmp_path, wall):
    p = tmp_path / "gate.json"
    g = G.MotionGate(p, clock=wall)
    for content in ("", "not json", "[]", "null", '{"armed_until": "soon"}'):
        p.write_text(content)
        assert g.status().armed is False


def test_forged_long_window_in_file_is_not_honoured(tmp_path, wall):
    p = tmp_path / "gate.json"
    p.write_text(json.dumps({"armed_at": wall.t, "armed_until": wall.t + 86_400,
                             "moves_left": 5, "armed_by": "cli"}))
    assert G.MotionGate(p, clock=wall).status().armed is False


def test_forged_budget_in_file_is_not_honoured(tmp_path, wall):
    p = tmp_path / "gate.json"
    p.write_text(json.dumps({"armed_at": wall.t, "armed_until": wall.t + 30,
                             "moves_left": 9999, "armed_by": "cli"}))
    assert G.MotionGate(p, clock=wall).status().armed is False


def test_armed_in_the_future_is_not_honoured(tmp_path, wall):
    p = tmp_path / "gate.json"
    p.write_text(json.dumps({"armed_at": wall.t + 500, "armed_until": wall.t + 530,
                             "moves_left": 2, "armed_by": "cli"}))
    assert G.MotionGate(p, clock=wall).status().armed is False


def test_symlinked_gate_file_is_not_honoured(tmp_path, wall):
    real = tmp_path / "real.json"
    real.write_text(json.dumps({"armed_at": wall.t, "armed_until": wall.t + 30,
                                "moves_left": 2, "armed_by": "cli"}))
    link = tmp_path / "gate.json"
    link.symlink_to(real)
    assert G.MotionGate(link, clock=wall).status().armed is False


def test_gate_file_is_private(gate):
    gate.arm(seconds=30, moves=1)
    mode = stat.S_IMODE(os.stat(gate.path).st_mode)
    assert mode & 0o077 == 0


def test_two_gate_objects_share_state_via_file(tmp_path, wall):
    a = G.MotionGate(tmp_path / "g.json", clock=wall)
    b = G.MotionGate(tmp_path / "g.json", clock=wall)
    a.arm(seconds=30, moves=1)
    assert b.consume_move() is True
    assert a.status().armed is False


def test_default_path_is_the_registered_ephemeral_path(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import ephemeral_paths as ep
    monkeypatch.setenv(ep.env_for("rover_gate"), str(tmp_path / "x.json"))
    assert G.MotionGate().path == tmp_path / "x.json"
    assert str(ep.default_for("rover_gate")).startswith("/tmp/")


# ---- the LLM can never arm it -----------------------------------------------


def test_cli_refuses_to_arm_without_a_terminal(tmp_path):
    env = {**os.environ, "REACHY_ROVER_GATE_FILE": str(tmp_path / "g.json")}
    env.pop("REACHY_ROVER_ARM_ALLOW_NONTTY", None)
    r = subprocess.run(
        [sys.executable, "-m", "reachy_subconscious_expression_app.rover.gate", "arm", "30"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert r.returncode != 0
    assert not (tmp_path / "g.json").exists()


def test_cli_arms_with_explicit_human_override_and_reports(tmp_path):
    env = {**os.environ, "REACHY_ROVER_GATE_FILE": str(tmp_path / "g.json"),
           "REACHY_ROVER_ARM_ALLOW_NONTTY": "1"}
    r = subprocess.run(
        [sys.executable, "-m", "reachy_subconscious_expression_app.rover.gate", "arm", "30", "--moves", "2"],
        env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0, r.stderr
    r = subprocess.run(
        [sys.executable, "-m", "reachy_subconscious_expression_app.rover.gate", "status"],
        env=env, capture_output=True, text=True, timeout=30)
    assert "armed" in r.stdout.lower()
    r = subprocess.run(
        [sys.executable, "-m", "reachy_subconscious_expression_app.rover.gate", "disarm"],
        env=env, capture_output=True, text=True, timeout=30)
    assert r.returncode == 0
    assert G.MotionGate(tmp_path / "g.json").status().armed is False


def test_tool_modules_never_call_arm():
    """Structural guard: nothing the model can reach may call ``arm``."""
    from reachy_subconscious_expression_app.conscious import conv_rover_tool
    from reachy_subconscious_expression_app.rover import link, tools
    for mod in (tools, link, conv_rover_tool):
        tree = ast.parse(inspect.getsource(mod))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and node.attr in {"arm", "_write_state"}:
                pytest.fail(f"{mod.__name__} touches gate.{node.attr}")
            if isinstance(node, ast.Name) and node.id in {"arm"}:
                pytest.fail(f"{mod.__name__} references arm")


def test_gate_has_no_user_settings_backdoor():
    """The conv settings tool writes user_settings; the gate must not live there."""
    tree = ast.parse(inspect.getsource(G))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert "user_settings" not in (node.module or "")
            assert all(a.name != "user_settings" for a in node.names)
        if isinstance(node, ast.Import):
            assert all("user_settings" not in a.name for a in node.names)


def test_failed_write_leaves_no_tmp_file_and_stays_disarmed(tmp_path, wall, monkeypatch):
    g = G.MotionGate(tmp_path / "g.json", clock=wall)

    def boom(fd, data):
        raise OSError("tmpfs full")

    monkeypatch.setattr(G.os, "write", boom)
    with pytest.raises(OSError):
        g.arm(seconds=30, moves=1)
    monkeypatch.undo()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".tmp")] == []
    assert g.status().armed is False
