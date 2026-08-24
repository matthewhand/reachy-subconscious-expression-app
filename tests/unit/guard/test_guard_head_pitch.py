"""Tests for the guard head-pitch override (look up/down slider).

Open-loop, cooperative (no second motor owner), all offline + mocked:

  * the sticky file-backed head-pitch CONTRACT (live_contracts) — write/read,
    clamp-on-write, clear, and fail-safe defaults (absent/junk/out-of-range ->
    None = sweep controls the head);
  * the PatrolController applying it: when set, a numeric pitch is passed as the
    head hint to pan_to on every pan (overriding the sweep's coarse cue) and
    wins over the centre-neutral re-square; None leaves the sweep's head hints
    byte-for-byte unchanged; a failing hook fails safe to None;
  * the POST /guard/head_pitch ROUTE + the /guard/status field.

The pitch file is redirected into ``tmp_path`` (the project conftest isolates it
for every test) so nothing here touches the live robot's head.
"""

from __future__ import annotations

import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.guard.patrol import (
    PatrolController,
    build_sweep_plan,
)
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def pitch_path(tmp_path, monkeypatch):
    p = tmp_path / "head-pitch"
    monkeypatch.setenv("REACHY_GUARD_HEAD_PITCH_FILE", str(p))
    return p


# --------------------------------------------------------------------------
# Contract layer
# --------------------------------------------------------------------------


def test_absent_reads_none(pitch_path):
    assert lc.read_head_pitch() is None


def test_write_read_roundtrip(pitch_path):
    assert lc.write_head_pitch(12.5) is True
    assert lc.read_head_pitch() == pytest.approx(12.5)


def test_read_is_non_destructive(pitch_path):
    lc.write_head_pitch(8.0)
    assert lc.read_head_pitch() == pytest.approx(8.0)
    assert lc.read_head_pitch() == pytest.approx(8.0)  # sticky
    assert pitch_path.exists()


def test_none_clears_the_override(pitch_path):
    lc.write_head_pitch(10.0)
    assert lc.write_head_pitch(None) is True
    assert lc.read_head_pitch() is None
    assert not pitch_path.exists()


def test_over_range_is_clamped_on_write(pitch_path):
    assert lc.write_head_pitch(999.0) is True
    assert lc.read_head_pitch() == pytest.approx(lc.HEAD_PITCH_MAX_DEG)
    assert lc.write_head_pitch(-999.0) is True
    assert lc.read_head_pitch() == pytest.approx(-lc.HEAD_PITCH_MAX_DEG)


def test_non_finite_is_rejected(pitch_path):
    assert lc.write_head_pitch(float("inf")) is False
    assert lc.write_head_pitch(float("nan")) is False
    assert lc.read_head_pitch() is None


@pytest.mark.parametrize("junk", ["", "  ", "banana", "1e999"])
def test_malformed_reads_none(pitch_path, junk):
    pitch_path.write_text(junk, encoding="utf-8")
    assert lc.read_head_pitch() is None


def test_out_of_range_file_reads_none(pitch_path):
    # A hand-tampered file past the bound fails safe (never drives a wild pitch).
    pitch_path.write_text("80.0", encoding="utf-8")
    assert lc.read_head_pitch() is None


# --------------------------------------------------------------------------
# Controller layer
# --------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.pans: list[tuple] = []   # (yaw, head, dur)

    def pan_to(self, yaw, head, dur):
        self.pans.append((yaw, head, dur))

    def capture_frame(self):
        return object()

    def detect(self, frame):
        return []

    def noop(self, *a, **k):
        return None


def make_controller(*, pitch_get=None, stand=False, center=None, yaw_extent=0.6):
    rec = Recorder()
    ctrl = PatrolController(
        pan_to=rec.pan_to,
        capture_frame=rec.capture_frame,
        detect=rec.detect,
        announce=rec.noop,
        track=rec.noop,
        play_primitive=rec.noop,
        sleep=rec.noop,
        now=lambda: 0.0,
        sweep_plan=build_sweep_plan(yaw_extent=yaw_extent),
        head_pitch_get=pitch_get,
        stand_up_straight=stand,
        center_to_neutral=center,
    )
    return ctrl, rec


def test_no_hook_passes_string_head_hint():
    ctrl, rec = make_controller(pitch_get=None)
    ctrl.step()
    _yaw, head, _dur = rec.pans[-1]
    assert isinstance(head, str)   # the sweep's own hint, unchanged


def test_pitch_override_passes_numeric_head_hint():
    ctrl, rec = make_controller(pitch_get=lambda: 15.0)
    ctrl.step()
    _yaw, head, _dur = rec.pans[-1]
    assert head == pytest.approx(15.0)   # the held pitch overrides the hint


def test_pitch_override_wins_over_center_neutral():
    calls = {"n": 0}

    def center():
        calls["n"] += 1

    # Start the sweep cursor at the centre position (yaw 0) where stand-up-straight
    # would normally re-square via center_to_neutral.
    ctrl, rec = make_controller(pitch_get=lambda: -10.0, stand=True, center=center)
    ctrl._pos_index = next(i for i, p in enumerate(ctrl.sweep_plan)
                           if abs(p[0]) < 1e-9)
    ctrl.step()
    assert calls["n"] == 0                       # re-square skipped
    assert rec.pans[-1][1] == pytest.approx(-10.0)  # pitch applied instead


def test_failing_hook_fails_safe_to_sweep_hint():
    def boom():
        raise RuntimeError("slider backend down")

    ctrl, rec = make_controller(pitch_get=boom)
    ctrl.step()
    assert isinstance(rec.pans[-1][1], str)   # fell back to the sweep hint


def test_none_hook_value_uses_sweep_hint():
    ctrl, rec = make_controller(pitch_get=lambda: None)
    ctrl.step()
    assert isinstance(rec.pans[-1][1], str)


# --------------------------------------------------------------------------
# Route + status layer
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(server.app)


def test_route_sets_and_clears_pitch(client, pitch_path):
    r = client.post("/guard/head_pitch", json={"pitch": 12.0})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["pitch"] == pytest.approx(12.0)
    assert lc.read_head_pitch() == pytest.approx(12.0)

    r = client.post("/guard/head_pitch", json={"pitch": None})
    assert r.json()["pitch"] is None
    assert lc.read_head_pitch() is None


def test_route_clamps_over_range(client, pitch_path):
    r = client.post("/guard/head_pitch", json={"pitch": 999.0})
    assert r.json()["pitch"] == pytest.approx(lc.HEAD_PITCH_MAX_DEG)


def test_route_reports_engaged_state(client, pitch_path):
    lc.write_guardian_state("IDLE", guard_mode_engaged=False)
    body = client.post("/guard/head_pitch", json={"pitch": 5.0}).json()
    assert body["engaged"] is False and body["note"]
    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    body = client.post("/guard/head_pitch", json={"pitch": 5.0}).json()
    assert body["engaged"] is True and body["note"] is None


def test_status_reports_head_pitch(client, pitch_path):
    assert client.get("/guard/status").json()["head_pitch"] is None
    lc.write_head_pitch(9.0)
    assert client.get("/guard/status").json()["head_pitch"] == pytest.approx(9.0)


def test_route_is_behind_family_tier(client):
    family_dep = server._FAMILY[0].dependency
    route = next(r for r in server.app.routes
                 if getattr(r, "path", "") == "/guard/head_pitch")
    deps = [d.call for d in route.dependant.dependencies]
    assert family_dep in deps
    assert "POST" in route.methods


def test_guard_html_renders_head_pitch_slider(client):
    """The retired Guard tab had a slider; the Operating Mode panel uses
    Up/Level/Down/Auto buttons over the same /guard/head_pitch route."""
    t = client.get("/guard").text
    for tid in ("guard-head-pitch", "guard-pitch-up", "guard-pitch-level",
                "guard-pitch-down", "guard-pitch-clear"):
        assert f'data-testid="{tid}"' in t, tid
    js = (Path(__file__).resolve().parents[3]
          / "reachy_subconscious_expression_app/webui/static/glance_mode.js"
          ).read_text(encoding="utf-8")
    assert "/guard/head_pitch" in js
