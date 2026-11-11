"""Avatar Preview samples evaluate() into pos/quat frames without enqueuing."""

from __future__ import annotations

import numpy as np

from reachy_subconscious_expression_app.expression.preview_frames import (
    sample_preview_frames,
    _pos_quat,
)


class _FakeMove:
    duration = 0.12

    def evaluate(self, t):
        T = np.eye(4)
        T[2, 3] = float(t)
        T[0, 3] = 0.01
        return T, np.array([0.2, -0.2]), 0.05


def test_pos_quat_from_4x4():
    T = np.eye(4)
    T[0, 3] = 0.1
    T[1, 3] = -0.2
    T[2, 3] = 0.03
    pq = _pos_quat(T)
    assert pq is not None
    pos, quat = pq
    assert pos == [0.1, -0.2, 0.03]
    assert abs(quat[3] - 1.0) < 1e-6


def test_sample_preview_frames_uses_evaluate(monkeypatch):
    import reachy_subconscious_expression_app.expression.preview_frames as pf

    monkeypatch.setattr(pf, "_load_move", lambda name, kind: _FakeMove())
    frames, dur = sample_preview_frames("nod1", "dance")
    assert frames
    assert dur >= 0.08
    assert frames[0]["t"] == 0.0
    assert len(frames[0]["pos"]) == 3
    assert len(frames[0]["quat"]) == 4
    assert frames[0]["antennas"] == [0.2, -0.2]
    assert frames[-1]["pos"][2] >= frames[0]["pos"][2]


def test_sample_unknown_returns_empty():
    frames, dur = sample_preview_frames("definitely-not-a-move", "dance")
    assert frames == []
    assert dur == 0.0


def test_sample_skips_non_motion_kinds():
    assert sample_preview_frames("x", None) == ([], 0.0)
    assert sample_preview_frames("x", "posture") == ([], 0.0)


def test_sample_real_dance_if_library_present():
    try:
        from reachy_mini_dances_library.collection.dance import AVAILABLE_MOVES
    except ImportError:
        import pytest
        pytest.skip("dance library not installed")
    name = next(iter(AVAILABLE_MOVES))
    frames, dur = sample_preview_frames(name, "dance")
    assert frames, f"expected frames for {name}"
    assert dur > 0
    assert frames[0]["quat"][0] ** 2 + frames[0]["quat"][1] ** 2 + frames[0]["quat"][2] ** 2 + frames[0]["quat"][3] ** 2 > 0.5
