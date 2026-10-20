"""Issue #77 — clip playback honours intensity, eases the first frame,
strips antennas from ambient/micro-expression sources.

TDD: a fake ReachyMini records ``(t, group, target)`` from ``play_move`` /
``set_target`` so we can assert trajectory, not just kwargs.
"""

from __future__ import annotations

import math
from typing import Any

import numpy as np
import pytest

from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.expression.primitives import (
    Primitive,
    PrimitiveRegistry,
)
from reachy_subconscious_expression_app.subconscious import motion_executor
from reachy_subconscious_expression_app.subconscious.motion_executor import (
    execute_desire,
)


PLAY_HZ = 100.0
MAX_STEP_DEG = 5.0
MIN_GOTO_S = 0.3


# ---------------------------------------------------------------------------
# Fake clip + fake ReachyMini
# ---------------------------------------------------------------------------


def head_pose(yaw_deg: float, pitch_deg: float = 0.0) -> np.ndarray:
    """Rz(yaw) @ Ry(pitch) as a 4x4, matching ``create_head_pose`` convention."""
    y = math.radians(float(yaw_deg))
    p = math.radians(float(pitch_deg))
    cy, sy = math.cos(y), math.sin(y)
    cp, sp = math.cos(p), math.sin(p)
    t = np.eye(4)
    t[0, 0], t[0, 1], t[0, 2] = cy * cp, -sy, cy * sp
    t[1, 0], t[1, 1], t[1, 2] = sy * cp, cy, sy * sp
    t[2, 0], t[2, 1], t[2, 2] = -sp, 0.0, cp
    return t


def yaw_deg(head: Any) -> float:
    t = np.asarray(head, dtype=float)
    return math.degrees(math.atan2(float(t[1, 0]), float(t[0, 0])))


def pitch_deg(head: Any) -> float:
    t = np.asarray(head, dtype=float)
    return math.degrees(math.asin(max(-1.0, min(1.0, -float(t[2, 0])))))


def _cosine(u: float) -> float:
    u = 0.0 if u < 0.0 else 1.0 if u > 1.0 else u
    return 0.5 - 0.5 * math.cos(math.pi * u)


def _blend(a: Any, b: Any, s: float) -> Any:
    if a is None:
        return b
    if b is None:
        return a
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return float(a) + s * (float(b) - float(a))
    aa, bb = np.asarray(a, dtype=float), np.asarray(b, dtype=float)
    return aa + s * (bb - aa)


class FakeClip:
    """Recorded-style move: large head yaw, opposing antenna wiggle, body yaw.

    ``evaluate(0)`` is deliberately far from rest so an ``initial_goto_duration=0``
    playback steps more than 5 deg on the first tick.
    """

    duration = 1.0
    YAW_AMP_DEG = 40.0
    PITCH_AMP_DEG = 10.0
    ANT_AMP_RAD = 1.0          # ~57 deg each; opposing = wiggle
    BODY_AMP_RAD = math.radians(15.0)

    def evaluate(self, t: float):
        t = float(t)
        # Start offset + a full-cycle swing so range is well above 20% of rest.
        yaw = self.YAW_AMP_DEG * math.cos(2.0 * math.pi * t)
        pitch = self.PITCH_AMP_DEG * math.sin(2.0 * math.pi * t)
        wiggle = self.ANT_AMP_RAD * math.sin(2.0 * math.pi * t * 2.0)
        antennas = np.array([wiggle, -wiggle], dtype=float)
        body = self.BODY_AMP_RAD * math.cos(2.0 * math.pi * t)
        return head_pose(yaw, pitch), antennas, body


class RecordingReachy:
    """Fake ReachyMini: ``play_move`` streams ``evaluate`` at 100 Hz and
    records ``(t, group, target)`` for head / antennas / body_yaw.

    Mirrors the SDK: ``initial_goto_duration=0`` jumps to frame 0; a positive
    duration eases from the current pose with a cosine (min-jerk-shaped) ramp.
    """

    def __init__(self) -> None:
        self.t = 0.0
        self.records: list[tuple[float, str, Any]] = []
        self.head = np.eye(4)
        self.antennas = np.array([0.0, 0.0])
        self.body_yaw = 0.0
        self.play_kwargs: list[dict] = []

    def get_current_joint_positions(self):
        return ([float(self.body_yaw)] + [0.0] * 6, list(self.antennas))

    def set_target(self, head=None, antennas=None, body_yaw=None, **_k):
        if head is not None:
            self.head = head
            self.records.append((self.t, "head", head))
        if antennas is not None:
            self.antennas = np.asarray(antennas, dtype=float)
            self.records.append((self.t, "antennas", np.array(self.antennas)))
        if body_yaw is not None:
            self.body_yaw = float(body_yaw)
            self.records.append((self.t, "body_yaw", float(body_yaw)))

    def goto_target(self, head=None, antennas=None, body_yaw=None,
                    duration=0.5, **_k):
        n = max(1, int(round(float(duration) * PLAY_HZ)))
        dt = 1.0 / PLAY_HZ
        h0, a0, y0 = self.head, self.antennas, self.body_yaw
        for i in range(1, n + 1):
            s = _cosine(i / n)
            self.t += dt
            self.set_target(
                head=_blend(h0, head, s) if head is not None else None,
                antennas=_blend(a0, antennas, s) if antennas is not None else None,
                body_yaw=_blend(y0, body_yaw, s) if body_yaw is not None else None,
            )

    def play_move(self, move, sound=True, initial_goto_duration=0.0,
                  play_frequency=PLAY_HZ, **_k):
        self.play_kwargs.append({
            "sound": sound,
            "initial_goto_duration": initial_goto_duration,
        })
        hz = float(play_frequency) or PLAY_HZ
        dt = 1.0 / hz
        h0, a0, y0 = move.evaluate(0.0)
        goto = float(initial_goto_duration or 0.0)
        if goto > 0.0:
            self.goto_target(head=h0, antennas=a0, body_yaw=y0, duration=goto)
        else:
            self.set_target(head=h0, antennas=a0, body_yaw=y0)
            self.t += dt
        dur = float(getattr(move, "duration", 0.0) or 0.0)
        t = 0.0
        while t <= dur + 1e-9:
            h, a, y = move.evaluate(t)
            self.set_target(head=h, antennas=a, body_yaw=y)
            self.t += dt
            t += dt


def _registry(*, dances=(), emotions=("calming1",)):
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, "", 1.0) for n in dances},
        emotions={n: Primitive("emotion", n, "", 1.0) for n in emotions},
    )


def _play(monkeypatch, desire, clip, reachy=None):
    monkeypatch.setattr(motion_executor, "build_move", lambda name, kind: clip)
    r = reachy or RecordingReachy()
    execute_desire(desire, r, _registry(
        dances=("side_to_side_sway",),
        emotions=("calming1",),
    ))
    return r


def _group(records, group: str) -> list[tuple[float, Any]]:
    return [(t, tgt) for t, g, tgt in records if g == group]


def _range_deg(values: list[float]) -> float:
    if not values:
        return 0.0
    return max(values) - min(values)


# ---------------------------------------------------------------------------
# Helpers (easing / scaling) — small reusable motion/ module
# ---------------------------------------------------------------------------


def test_cosine_ease_is_zero_at_start_one_at_end():
    from reachy_subconscious_expression_app.motion.ease import cosine_ease
    assert cosine_ease(0.0) == pytest.approx(0.0)
    assert cosine_ease(1.0) == pytest.approx(1.0)
    mid = cosine_ease(0.5)
    assert 0.49 < mid < 0.51
    # Cosine ease is slower at the ends than linear (min-jerk-shaped).
    assert cosine_ease(0.1) < 0.1
    assert cosine_ease(0.9) > 0.9


def test_scale_around_rest_formula():
    from reachy_subconscious_expression_app.motion.scale import scale_scalar
    rest, start, frame, k = 0.1, 0.5, 1.5, 0.2
    assert scale_scalar(frame, start=start, rest=rest, intensity=k) == pytest.approx(
        rest + k * (frame - start)
    )


def test_antenna_scale_zero_for_ambient_and_micro():
    from reachy_subconscious_expression_app.motion.scale import antenna_scale_for
    amb = MotionDesire(source="ambient", intent="acknowledge", intensity=0.2,
                       primitives=["calming1"])
    micro = MotionDesire(source="ambient", intent="acknowledge", intensity=0.2,
                         primitives=["micro_head"])
    explicit = MotionDesire(source="tool_call", intent="greet", intensity=0.8,
                            primitives=["side_to_side_sway"])
    assert antenna_scale_for(amb) == 0.0
    assert antenna_scale_for(micro) == 0.0
    assert antenna_scale_for(explicit) == pytest.approx(0.8)


# ---------------------------------------------------------------------------
# intensity + antenna policy, through execute_desire
# ---------------------------------------------------------------------------


def test_intensity_0_2_is_at_most_20_percent_of_clip_range_around_rest(monkeypatch):
    clip = FakeClip()
    raw_yaw, raw_ant, raw_body = [], [], []
    for i in range(int(clip.duration * PLAY_HZ) + 1):
        t = i / PLAY_HZ
        h, a, y = clip.evaluate(t)
        raw_yaw.append(yaw_deg(h))
        raw_ant.extend(math.degrees(float(x)) for x in a)
        raw_body.append(math.degrees(float(y)))
    clip_yaw_range = _range_deg(raw_yaw)
    clip_ant_range = _range_deg(raw_ant)
    clip_body_range = _range_deg(raw_body)
    assert clip_yaw_range > 10 and clip_ant_range > 10

    desire = MotionDesire(
        source="tool_call", intent="acknowledge", intensity=0.2,
        primitives=["calming1"],
    )
    r = _play(monkeypatch, desire, clip)

    played_yaw = [yaw_deg(tgt) for _, tgt in _group(r.records, "head")]
    played_ant = [
        math.degrees(float(x))
        for _, tgt in _group(r.records, "antennas") for x in np.asarray(tgt)
    ]
    played_body = [math.degrees(float(tgt)) for _, tgt in _group(r.records, "body_yaw")]

    assert _range_deg(played_yaw) <= 0.20 * clip_yaw_range + 0.5
    assert _range_deg(played_ant) <= 0.20 * clip_ant_range + 0.5
    assert _range_deg(played_body) <= 0.20 * clip_body_range + 0.5
    # Around rest (zeros on this fake): deviation <= 20% of the clip's range.
    envelope = 0.20 * clip_yaw_range + 0.5
    assert max(abs(x) for x in played_yaw) <= envelope


def test_ambient_source_moves_antennas_zero_deg(monkeypatch):
    desire = MotionDesire(
        source="ambient", intent="acknowledge", intensity=0.2,
        primitives=["calming1"],
    )
    r = _play(monkeypatch, desire, FakeClip())
    ants = _group(r.records, "antennas")
    for _t, tgt in ants:
        arr = np.asarray(tgt, dtype=float)
        assert float(np.max(np.abs(arr))) == pytest.approx(0.0, abs=1e-6)


def test_micro_expression_source_moves_antennas_zero_deg(monkeypatch):
    desire = MotionDesire(
        source="ambient", intent="acknowledge", intensity=0.2,
        primitives=["micro_head"],
    )
    r = RecordingReachy()
    execute_desire(desire, r, _registry())
    ants = _group(r.records, "antennas")
    for _t, tgt in ants:
        arr = np.asarray(tgt, dtype=float)
        assert float(np.max(np.abs(arr))) == pytest.approx(0.0, abs=1e-6)
    # Head-only: some head records, no body_yaw command (or body stays 0).
    assert _group(r.records, "head"), "micro-expression must move the head"
    bodies = [abs(float(tgt)) for _, tgt in _group(r.records, "body_yaw")]
    assert not bodies or max(bodies) < math.radians(0.5)


def test_dance_wiggle_blocked_unless_explicit_gesture(monkeypatch):
    clip = FakeClip()
    ambient = MotionDesire(
        source="ambient", intent="calm", intensity=1.0,
        primitives=["side_to_side_sway"],
    )
    r_amb = _play(monkeypatch, ambient, clip)
    for _t, tgt in _group(r_amb.records, "antennas"):
        arr = np.asarray(tgt, dtype=float)
        # Opposing wiggle would have |L| and |R| both large and opposite.
        assert float(np.max(np.abs(arr))) == pytest.approx(0.0, abs=1e-6)

    explicit = MotionDesire(
        source="tool_call", intent="amused", intensity=1.0,
        primitives=["side_to_side_sway"],
    )
    r_ex = _play(monkeypatch, explicit, FakeClip())
    ants = [np.asarray(tgt, dtype=float) for _, tgt in _group(r_ex.records, "antennas")]
    assert ants, "explicit dance may wiggle antennas"
    # Opposing signs somewhere in the clip = wiggle present.
    opposed = any(float(a[0]) * float(a[1]) < 0 for a in ants if abs(a[0]) > 1e-3)
    assert opposed


# ---------------------------------------------------------------------------
# first-frame ease, initial_goto_duration never 0
# ---------------------------------------------------------------------------


def test_play_move_never_passes_initial_goto_duration_zero(monkeypatch):
    desire = MotionDesire(
        source="tool_call", intent="acknowledge", intensity=0.2,
        primitives=["calming1"],
    )
    r = _play(monkeypatch, desire, FakeClip())
    assert r.play_kwargs, "play_move must have been called"
    for kw in r.play_kwargs:
        goto = kw["initial_goto_duration"]
        assert goto is not None
        assert float(goto) >= MIN_GOTO_S
        assert float(goto) != 0.0


def test_first_frame_eased_no_step_over_5_deg(monkeypatch):
    desire = MotionDesire(
        source="tool_call", intent="acknowledge", intensity=1.0,
        primitives=["calming1"],
    )
    r = _play(monkeypatch, desire, FakeClip())
    assert r.play_kwargs and float(r.play_kwargs[0]["initial_goto_duration"]) >= MIN_GOTO_S

    def _steps(group: str, to_deg) -> list[float]:
        # Only the first-frame ease (t <= MIN_GOTO_S): the clip itself may
        # swing faster once streaming, which is not this criterion.
        seq = [(t, tgt) for t, tgt in _group(r.records, group) if t <= MIN_GOTO_S + 1e-6]
        out = []
        for (_t0, a), (_t1, b) in zip(seq, seq[1:]):
            da = np.atleast_1d(to_deg(a))
            db = np.atleast_1d(to_deg(b))
            out.append(float(np.max(np.abs(db - da))))
        return out

    yaw_steps = _steps("head", yaw_deg)
    ant_steps = _steps("antennas", lambda a: np.degrees(np.asarray(a, dtype=float)))
    body_steps = _steps("body_yaw", lambda y: math.degrees(float(y)))
    for name, steps in (("head", yaw_steps), ("antennas", ant_steps), ("body", body_steps)):
        if not steps:
            continue
        assert max(steps) <= MAX_STEP_DEG + 1e-3, f"{name} step {max(steps):.2f} deg"


# ---------------------------------------------------------------------------
# stand_up_straight keeps chat torso yaw
# ---------------------------------------------------------------------------


def test_stand_up_straight_does_not_force_body_yaw_zero_during_chat(
        monkeypatch, tmp_path):
    import sys
    import types

    from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
    from reachy_subconscious_expression_app.core import live_contracts
    from reachy_subconscious_expression_app.guard import settings as gs

    utils = types.ModuleType("reachy_mini.utils")
    utils.create_head_pose = lambda **k: np.eye(4)
    mini = types.ModuleType("reachy_mini")
    mini.utils = utils
    monkeypatch.setitem(sys.modules, "reachy_mini", mini)
    monkeypatch.setitem(sys.modules, "reachy_mini.utils", utils)

    monkeypatch.setattr(antenna_mod, "HARD_DISABLE", True)
    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    live_contracts.write_guardian_state("LISTENING")

    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["stand_up_straight"])
    calls = []

    class Spy:
        def goto_target(self, **kw):
            calls.append(kw)

        def play_move(self, *a, **k):
            raise AssertionError("stand_up_straight must not play a clip")

    execute_desire(d, Spy(), _registry())
    assert calls, "stand_up_straight should goto_target"
    kw = calls[0]
    assert kw.get("body_yaw") is None or "body_yaw" not in kw
