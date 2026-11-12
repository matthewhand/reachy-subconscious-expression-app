"""Issue #103 — guardian exposes in-process stage-1 stats for the Camera pane."""
from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from tests.unit.guardian.test_idle_cpu_82 import _bare_guardian, _still_frame
from tests.unit.guardian.test_wave_cpu_84 import _g


def test_wave_dash_snapshot_from_in_process_counters(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_WAVE_STATS_FILE", str(tmp_path / "wave.json"))
    g = _g(frames=[_still_frame()], pose=None, statue=True)
    g._wave_stats.update({
        "stage1_ticks": 10, "stage1_motion": 2, "pose_runs": 2, "diff_skips": 8,
        "stage1_diff_sum": 0.08, "stage1_diff_n": 4, "stage1_diff_max": 0.04,
        "stage1_thresh": 0.02,
    })
    snap = g.wave_dash_snapshot()
    assert snap["stage1_ticks"] == 10
    assert snap["pose_runs"] == 2
    assert snap["diff_skips"] == 8
    assert snap["skip_pct"] == 80.0
    assert snap["stage1_diff_mean"] == pytest.approx(0.02)
    g.publish_wave_stats()
    path = tmp_path / "wave.json"
    assert path.is_file()
    saved = json.loads(path.read_text())
    assert saved["stage1_ticks"] == 10
    assert saved["skip_pct"] == 80.0
    blob = json.dumps(saved).lower()
    assert "/home/" not in blob and "192.168" not in blob


def test_live_guardian_registry_roundtrip():
    g = _bare_guardian()
    g._wave_stats_reset()
    Guardian._register_live(g)
    try:
        assert Guardian.live_guardian() is g
        assert g.wave_dash_snapshot()["stage1_ticks"] == 0
        assert g.wave_dash_snapshot()["skip_pct"] == 0.0
    finally:
        Guardian._unregister_live(g)
    assert Guardian.live_guardian() is not g
