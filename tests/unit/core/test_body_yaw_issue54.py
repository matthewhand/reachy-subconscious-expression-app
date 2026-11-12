"""Issue #54 — no torso yank: head/antenna-only gotos keep body_yaw, and
recorded moves play relative to the live torso yaw."""

from __future__ import annotations

import math

import numpy as np
import pytest

from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
from reachy_subconscious_expression_app.core import body_yaw
from reachy_subconscious_expression_app.core.motor_nudge import antennas_only_goto_kwargs


class Clip:
    duration = 1.0
    sound_path = None

    def evaluate(self, t):
        return np.eye(4), np.array([0.1, -0.1]), 0.0 + 0.05 * t


class Robot:
    def __init__(self, yaw):
        self.yaw = yaw
        self.gotos = []

    def get_current_joint_positions(self):
        return ([self.yaw] + [0.0] * 6, [0.0, 0.0])

    def goto_target(self, head=None, antennas=None, duration=0.5, method=None,
                    body_yaw=0.0):
        self.gotos.append(body_yaw)


def test_recorded_move_rebased_on_current_yaw():
    r = Robot(math.radians(30))
    mv = body_yaw.relative_to_current_yaw(Clip(), r)
    assert isinstance(mv, body_yaw.BodyYawOffsetMove)
    head, ant, yaw = mv.evaluate(0.0)
    assert yaw == pytest.approx(math.radians(30))
    _, _, yaw1 = mv.evaluate(1.0)
    assert yaw1 == pytest.approx(math.radians(30) + 0.05)   # relative motion kept
    # head turned with the torso (world-frame target rotated about z)
    assert math.atan2(head[1, 0], head[0, 0]) == pytest.approx(math.radians(30))
    assert mv.duration == 1.0 and mv.sound_path is None


def test_recorded_move_untouched_when_centred_or_disabled(monkeypatch):
    clip = Clip()
    assert body_yaw.relative_to_current_yaw(clip, Robot(0.0)) is clip
    assert body_yaw.relative_to_current_yaw(clip, object()) is clip
    monkeypatch.setenv("REACHY_MOVES_KEEP_BODY_YAW", "0")
    assert body_yaw.relative_to_current_yaw(clip, Robot(1.0)) is clip


def test_antenna_only_goto_keeps_body_yaw():
    kw = antennas_only_goto_kwargs({"left_antenna": 0.0, "right_antenna": 0.0})
    assert "body_yaw" in kw and kw["body_yaw"] is None


def test_gate_defaults_body_yaw_to_none():
    r = Robot(0.3)
    antenna_mod.gate_reachy(r)
    r.goto_target(head=np.eye(4), duration=0.5)            # head-only
    r.goto_target(head=np.eye(4), duration=0.5, body_yaw=0.0)   # explicit centre
    r.goto_target(np.eye(4), None, 0.5, None, 0.2)          # positional
    assert r.gotos == [None, 0.0, 0.2]
