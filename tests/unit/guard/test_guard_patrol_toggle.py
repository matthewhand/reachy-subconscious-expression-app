"""Tests for the guard patrol on/off toggle (automatic-panning toggle).

Two layers, all offline + mocked (no motors, no threads):

  * the sticky file-backed patrol-enabled CONTRACT (live_contracts) — write/read
    roundtrip and fail-safe defaults (absent/empty/malformed -> ON);
  * the PatrolController honouring the toggle: when OFF it HOLDS position (no
    sweep pan, no cursor advance) yet STILL captures/detects (so lock-on works)
    and STILL honours a manual pan — a stationary sentry. When ON (or with no
    hook) the sweep is byte-for-byte unchanged, and a hook that raises fails
    SAFE (treated as enabled, never freezes the patrol).

The flag file is redirected into ``tmp_path`` so nothing here touches the live
robot's ``/tmp/reachy-guard-patrol-enabled``.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.guard.patrol import (
    PatrolController,
    build_sweep_plan,
)
from reachy_subconscious_expression_app.webui import server


# --------------------------------------------------------------------------
# Contract layer
# --------------------------------------------------------------------------


@pytest.fixture
def flag_path(tmp_path, monkeypatch):
    p = tmp_path / "patrol-enabled"
    monkeypatch.setenv("REACHY_GUARD_PATROL_ENABLED_FILE", str(p))
    return p


def test_absent_flag_reads_enabled(flag_path):
    # Default ON so the patrol behaves exactly as before until toggled off.
    assert lc.read_patrol_enabled() is True


def test_write_read_roundtrip(flag_path):
    assert lc.write_patrol_enabled(False) is True
    assert lc.read_patrol_enabled() is False
    assert lc.write_patrol_enabled(True) is True
    assert lc.read_patrol_enabled() is True


def test_read_is_non_destructive(flag_path):
    lc.write_patrol_enabled(False)
    assert lc.read_patrol_enabled() is False
    # sticky: reading does NOT clear it (unlike the one-shot pan request)
    assert lc.read_patrol_enabled() is False
    assert flag_path.exists()


@pytest.mark.parametrize("junk", ["", "   ", "yes", "true", "banana", "2"])
def test_malformed_flag_fails_safe_to_enabled(flag_path, junk):
    flag_path.write_text(junk, encoding="utf-8")
    # Only an explicit "0" disables; anything else => keep watching.
    assert lc.read_patrol_enabled() is True


# --------------------------------------------------------------------------
# Controller layer
# --------------------------------------------------------------------------


@dataclass
class FakeDetection:
    label: str
    confidence: float


class Recorder:
    def __init__(self, frames=None):
        self.frames = list(frames or [])
        self._n = 0
        self.pans: list[float] = []
        self.captures = 0

    def pan_to(self, yaw, head, dur):
        self.pans.append(yaw)

    def capture_frame(self):
        self.captures += 1
        return object()

    def detect(self, frame):
        i = self._n
        self._n += 1
        return self.frames[i] if i < len(self.frames) else []

    def noop(self, *a, **k):
        return None


def make_controller(*, enabled_get=None, consume=None, frames=None, yaw_extent=0.6):
    rec = Recorder(frames)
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
        consume_pan_request=consume,
        patrol_enabled_get=enabled_get,
    )
    return ctrl, rec


def _one_shot(value):
    box = [value]

    def hook():
        return box.pop(0) if box else None

    return hook


def test_disabled_patrol_holds_position_no_pan_no_advance():
    ctrl, rec = make_controller(enabled_get=lambda: False)
    start = ctrl._pos_index
    ctrl.step()
    assert rec.pans == []                 # never panned
    assert ctrl._pos_index == start       # cursor held
    assert rec.captures == 1              # but it still watched


def test_disabled_patrol_still_captures_and_can_lock_on():
    # A detection while paused must still enter tracking (stationary sentry).
    frames = [[FakeDetection("person", 0.9)]]
    ctrl, rec = make_controller(enabled_get=lambda: False, frames=frames)
    ctrl.step()
    assert ctrl.tracking is True
    assert rec.pans == []                 # locked on without panning


def test_disabled_patrol_still_honours_manual_pan():
    # The operator can still aim a held sentry by hand. consume_pan_request
    # yields a PARSED absolute yaw float (what live_contracts.consume returns
    # for an ``angle:<f>`` token), not the raw token.
    ctrl, rec = make_controller(
        enabled_get=lambda: False, consume=_one_shot(0.5))
    ctrl.step()
    assert rec.pans, "manual pan must move the base even when patrol is paused"
    assert rec.pans[-1] == pytest.approx(0.5, abs=1e-3)


def test_enabled_patrol_sweeps_normally():
    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(enabled_get=lambda: True)
    start = ctrl._pos_index
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(plan[start][0])
    assert ctrl._pos_index == (start + 1) % len(plan)


def test_no_hook_is_byte_for_byte_normal_sweep():
    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(enabled_get=None)
    start = ctrl._pos_index
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(plan[start][0])
    assert ctrl._pos_index == (start + 1) % len(plan)


def test_failing_hook_fails_safe_to_enabled():
    def boom():
        raise RuntimeError("toggle backend down")

    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(enabled_get=boom)
    start = ctrl._pos_index
    ctrl.step()
    # A broken toggle must keep the patrol WATCHING, never freeze it.
    assert rec.pans[-1] == pytest.approx(plan[start][0])
    assert ctrl._pos_index == (start + 1) % len(plan)


# --------------------------------------------------------------------------
# Route layer — POST /guard/patrol + /guard/status field
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(server.app)


def test_route_disables_and_enables_patrol(client, flag_path):
    r = client.post("/guard/patrol", json={"enabled": False})
    assert r.status_code == 200 and r.json()["ok"] is True
    assert r.json()["enabled"] is False
    assert lc.read_patrol_enabled() is False

    r = client.post("/guard/patrol", json={"enabled": True})
    assert r.json()["enabled"] is True
    assert lc.read_patrol_enabled() is True


def test_route_missing_enabled_is_422(client, flag_path):
    # ``enabled`` is required by the schema (no friendly-400 ambiguity here).
    r = client.post("/guard/patrol", json={})
    assert r.status_code == 422


def test_route_reports_engaged_state(client, flag_path):
    lc.write_guardian_state("IDLE", guard_mode_engaged=False)
    r = client.post("/guard/patrol", json={"enabled": False})
    body = r.json()
    assert body["engaged"] is False
    assert body["note"]

    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    r = client.post("/guard/patrol", json={"enabled": True})
    body = r.json()
    assert body["engaged"] is True
    assert body["note"] is None


def test_status_reports_patrol_enabled(client, flag_path):
    lc.write_patrol_enabled(False)
    assert client.get("/guard/status").json()["patrol_enabled"] is False
    lc.write_patrol_enabled(True)
    assert client.get("/guard/status").json()["patrol_enabled"] is True


def test_status_defaults_patrol_enabled_true_when_unset(client, flag_path):
    # No flag written -> default ON, mirroring the contract default.
    assert client.get("/guard/status").json()["patrol_enabled"] is True


def test_route_is_behind_family_tier(client):
    family_dep = server._FAMILY[0].dependency
    route = next(r for r in server.app.routes
                 if getattr(r, "path", "") == "/guard/patrol")
    deps = [d.call for d in route.dependant.dependencies]
    assert family_dep in deps
    assert "POST" in route.methods


# --------------------------------------------------------------------------
# Template layer — guard.html renders the patrol toggle
# --------------------------------------------------------------------------


def test_guard_html_renders_patrol_toggle(client):
    """Legacy full Guard page retired; Operating Mode still has pan + engage."""
    t = client.get("/guard").text
    assert 'data-testid="guard-zone-controls"' in t or 'data-testid="panel-guard"' in t
    # the wire lives in glance_mode.js since the panel JS moved out-of-line
    js = (Path(__file__).resolve().parents[3]
          / "reachy_subconscious_expression_app/webui/static/glance_mode.js"
          ).read_text(encoding="utf-8")
    assert "/guard/pan" in js
    assert "/guard/patrol" in js
    assert 'data-testid="guard-patrol-on"' in t
    assert 'data-testid="guard-patrol-off"' in t
