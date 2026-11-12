"""Tests for M102 — cooperative WebUI guard pan controls (left/right/center).

Three layers, all offline + mocked (no motors, no threads, no real patrol):

  * the file-backed pan-request CONTRACT (live_contracts) — write/read/consume
    roundtrip, atomicity, and malformed-input safety;
  * the PatrolController honouring a request COOPERATIVELY on its next sweep
    step (steer to the sweep extreme/centre, then resume normal sweeping) via a
    FAKE consume hook + a recorder — never driving a real motor;
  * the POST /guard/pan ROUTE — writes the contract, 400s on a bad direction,
    sits behind the FAMILY auth tier, and reports the live engaged state.

The pan-request file is redirected into ``tmp_path`` (the project conftest also
isolates it for every test), so nothing here touches the live robot's
``/tmp/reachy-guard-pan-request``.
"""

from __future__ import annotations

import importlib
from pathlib import Path
import os
from dataclasses import dataclass

import pytest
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
def pan_path(tmp_path, monkeypatch):
    """Redirect the pan-request contract into tmp_path and return the Path."""
    p = tmp_path / "pan-req"
    monkeypatch.setenv("REACHY_GUARD_PAN_REQUEST_FILE", str(p))
    return p


def test_contract_empty_reads_back_none(pan_path):
    assert lc.read_pan_request() is None
    assert lc.consume_pan_request() is None


@pytest.mark.parametrize("direction", ["left", "right", "center"])
def test_contract_write_read_consume_roundtrip(pan_path, direction):
    assert lc.write_pan_request(direction) is True
    # peek is non-destructive — twice still reads the same token
    assert lc.read_pan_request() == direction
    assert lc.read_pan_request() == direction
    assert pan_path.exists()
    # consume returns it AND clears the file (fires exactly once)
    assert lc.consume_pan_request() == direction
    assert not pan_path.exists()
    assert lc.read_pan_request() is None


def test_contract_write_is_case_insensitive_and_trimmed(pan_path):
    assert lc.write_pan_request("  LEFT  ") is True
    assert lc.consume_pan_request() == "left"


def test_contract_write_rejects_bad_direction_and_writes_nothing(pan_path):
    assert lc.write_pan_request("up") is False
    assert lc.write_pan_request("") is False
    assert lc.write_pan_request("diagonal") is False
    assert lc.read_pan_request() is None
    assert not pan_path.exists()


def test_contract_atomic_no_partial_token_left_behind(pan_path):
    # An atomic tmp+rename write must never leave a sidecar .tmp in the dir.
    lc.write_pan_request("right")
    leftovers = [p.name for p in pan_path.parent.iterdir()
                 if p.name != pan_path.name]
    assert leftovers == []


def test_contract_last_writer_wins(pan_path):
    lc.write_pan_request("left")
    lc.write_pan_request("right")
    # the second write replaces the pending token (operator's latest intent)
    assert lc.consume_pan_request() == "right"


def test_contract_malformed_file_is_ignored_never_raises(pan_path):
    pan_path.write_text("garbage tokens here\n")
    # peek ignores it, consume ignores it AND clears it so junk can't stick
    assert lc.read_pan_request() is None
    assert lc.consume_pan_request() is None
    assert not pan_path.exists()


def test_contract_empty_file_reads_back_none(pan_path):
    pan_path.write_text("")
    assert lc.read_pan_request() is None
    assert lc.consume_pan_request() is None


def test_pan_directions_vocabulary():
    assert lc.PAN_DIRECTIONS == frozenset({"left", "right", "center"})
    assert lc.PAN_LEFT == "left"
    assert lc.PAN_RIGHT == "right"
    assert lc.PAN_CENTER == "center"


# ---- numeric ANGLE pan requests (WebUI slider) -------------------------

def test_contract_angle_roundtrip(pan_path):
    assert lc.write_pan_request(0.3) is True
    assert lc.read_pan_request() == pytest.approx(0.3)
    # consume returns the float AND clears the file
    assert lc.consume_pan_request() == pytest.approx(0.3)
    assert not pan_path.exists()


def test_contract_angle_zero_is_valid_not_none(pan_path):
    # 0.0 (centre) must NOT be confused with "no request".
    assert lc.write_pan_request(0.0) is True
    val = lc.consume_pan_request()
    assert val == 0.0
    assert isinstance(val, float)


def test_contract_angle_negative(pan_path):
    assert lc.write_pan_request(-0.42) is True
    assert lc.consume_pan_request() == pytest.approx(-0.42)


@pytest.mark.parametrize("bad", [10.0, -10.0, float("inf"), float("nan")])
def test_contract_angle_out_of_range_or_nonfinite_rejected(pan_path, bad):
    assert lc.write_pan_request(bad) is False
    assert lc.read_pan_request() is None
    assert not pan_path.exists()


def test_contract_bool_is_not_an_angle(pan_path):
    # bool is an int subclass — must be rejected, never written as angle:1.
    assert lc.write_pan_request(True) is False
    assert lc.write_pan_request(False) is False
    assert not pan_path.exists()


def test_contract_angle_malformed_token_reads_none(pan_path):
    pan_path.write_text("angle:not-a-number\n")
    assert lc.read_pan_request() is None
    assert lc.consume_pan_request() is None


def test_contract_angle_then_direction_last_writer_wins(pan_path):
    assert lc.write_pan_request(0.2) is True
    assert lc.write_pan_request("left") is True
    assert lc.consume_pan_request() == "left"


# --------------------------------------------------------------------------
# Patrol layer — cooperative honouring via a fake consume hook
# --------------------------------------------------------------------------


@dataclass
class FakeDetection:
    label: str
    confidence: float


class Recorder:
    """Records injected calls + scripts what each detect() cycle sees."""

    def __init__(self, frames=None):
        self.frames = list(frames or [])
        self._n = 0
        self.pans: list[float] = []

    def pan_to(self, yaw, head, dur):
        self.pans.append(yaw)

    def capture_frame(self):
        return object()

    def detect(self, frame):
        i = self._n
        self._n += 1
        return self.frames[i] if i < len(self.frames) else []

    def noop(self, *a, **k):
        return None


def make_controller(consume=None, frames=None, yaw_extent=0.6):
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
    )
    return ctrl, rec


def _one_shot(direction):
    """A consume hook that yields ``direction`` once, then None forever."""
    box = [direction]

    def hook():
        return box.pop(0) if box else None

    return hook


def test_patrol_left_request_steers_to_max_yaw_on_next_step():
    plan = build_sweep_plan(yaw_extent=0.6)
    left_yaw = max(p[0] for p in plan)
    ctrl, rec = make_controller(consume=_one_shot("left"))
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(left_yaw)


def test_patrol_right_request_steers_to_min_yaw_on_next_step():
    plan = build_sweep_plan(yaw_extent=0.6)
    right_yaw = min(p[0] for p in plan)
    ctrl, rec = make_controller(consume=_one_shot("right"))
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(right_yaw)


def test_patrol_center_request_steers_to_zero_on_next_step():
    ctrl, rec = make_controller(consume=_one_shot("center"))
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(0.0)


def test_patrol_resumes_normal_sweep_after_honouring_request():
    plan = build_sweep_plan(yaw_extent=0.6)
    left_idx = max(range(len(plan)), key=lambda i: plan[i][0])
    ctrl, rec = make_controller(consume=_one_shot("left"))
    ctrl.step()  # panned to the left extreme, then advanced one position
    assert ctrl._pos_index == (left_idx + 1) % len(plan)
    ctrl.step()  # no pending request now -> ordinary sweep continues
    assert rec.pans[-1] == pytest.approx(plan[(left_idx + 1) % len(plan)][0])


def test_patrol_no_request_sweeps_unchanged():
    # A hook that always returns None must leave the sweep byte-for-byte normal.
    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(consume=lambda: None)
    for _ in range(len(plan)):
        ctrl.step()
    assert rec.pans == [p[0] for p in plan]


def test_patrol_default_no_hook_sweeps_unchanged():
    # No consume hook injected at all (the production default for older callers).
    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(consume=None)
    for _ in range(len(plan)):
        ctrl.step()
    assert rec.pans == [p[0] for p in plan]


def test_patrol_malformed_or_raising_hook_is_ignored():
    plan = build_sweep_plan(yaw_extent=0.6)

    def boom():
        raise RuntimeError("bad contract")

    ctrl, rec = make_controller(consume=boom)
    ctrl.step()  # must not raise; falls through to a normal sweep
    assert rec.pans[-1] == pytest.approx(plan[0][0])


def test_patrol_unknown_direction_from_hook_is_ignored():
    plan = build_sweep_plan(yaw_extent=0.6)
    ctrl, rec = make_controller(consume=_one_shot("sideways"))
    ctrl.step()
    # unrecognised direction -> no reposition -> normal first-position sweep
    assert rec.pans[-1] == pytest.approx(plan[0][0])


def test_patrol_request_does_not_disturb_detection_lockon():
    # A pan request fires BEFORE capture/detect, so a detection on the requested
    # position still locks on + tracks normally (M98/M103 hooks unaffected).
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(consume=_one_shot("right"), frames=[[det]])
    ctrl.step()
    assert ctrl.tracking is True


def test_patrol_consume_uses_real_contract_end_to_end(pan_path):
    # Wire the REAL live_contracts.consume_pan_request (as the orchestrator does)
    # against the tmp contract: a written request is honoured on the next step.
    plan = build_sweep_plan(yaw_extent=0.6)
    right_yaw = min(p[0] for p in plan)
    lc.write_pan_request("right")
    ctrl, rec = make_controller(consume=lc.consume_pan_request)
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(right_yaw)
    # the contract was consumed — a second step finds nothing pending
    assert lc.read_pan_request() is None


def test_direction_pan_runs_when_auto_sweep_paused():
    """WebUI left/right/center must pan even if patrol auto-sweep is OFF."""
    plan = build_sweep_plan(yaw_extent=0.6)
    left_yaw = max(p[0] for p in plan)
    ctrl, rec = make_controller(consume=_one_shot("left"))
    ctrl.patrol_enabled_get = lambda: False
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(left_yaw)


# --------------------------------------------------------------------------
# Patrol layer — manual pan INTERRUPTS an active lock-on
# --------------------------------------------------------------------------


def _scripted(*values):
    """A consume hook yielding each value in turn, then None forever.

    Lets a test feed None on the lock-on sweep step (so the sweep consumer sees
    nothing) and a direction on the following tracking step (so the interrupt
    consumer is the one that fires)."""
    box = list(values)

    def hook():
        return box.pop(0) if box else None

    return hook


def _lock_on(consume, label="person"):
    """Build a controller and drive ONE sweep step that sees ``label`` so it
    locks on. Returns (ctrl, rec) already in tracking mode."""
    ctrl, rec = make_controller(
        consume=consume, frames=[[FakeDetection(label, 0.9)]])
    ctrl.step()
    assert ctrl.tracking is True
    return ctrl, rec


def test_tracked_label_property_reflects_lockon_state():
    ctrl, rec = make_controller(consume=lambda: None)
    assert ctrl.tracked_label is None  # sweeping
    ctrl, rec = _lock_on(_scripted(None))
    assert ctrl.tracked_label == "person"


def test_pan_during_lockon_breaks_tracking_and_pans_immediately():
    plan = build_sweep_plan(yaw_extent=0.6)
    left_yaw = max(p[0] for p in plan)
    left_idx = max(range(len(plan)), key=lambda i: plan[i][0])
    # None on the lock-on sweep step, then "left" arrives DURING tracking.
    ctrl, rec = _lock_on(_scripted(None, "left"))
    n_before = len(rec.pans)
    ctrl.step()  # tracking step: the manual pan breaks the lock-on AND pans
    assert ctrl.tracking is False
    assert ctrl.tracked_label is None
    assert ctrl._pos_index == left_idx
    # Operator click must move the body on THIS step (not after pan_interval).
    assert len(rec.pans) == n_before + 1
    assert rec.pans[-1] == pytest.approx(left_yaw)


@pytest.mark.parametrize("direction,pick", [
    ("left", max), ("right", min), ("center", None)])
def test_pan_during_lockon_honours_each_direction(direction, pick):
    plan = build_sweep_plan(yaw_extent=0.6)
    if pick is None:
        want = min(range(len(plan)), key=lambda i: abs(plan[i][0]))
    else:
        want = pick(range(len(plan)), key=lambda i: plan[i][0])
    ctrl, rec = _lock_on(_scripted(None, direction))
    ctrl.step()
    assert ctrl.tracking is False
    assert ctrl._pos_index == want


def test_pan_during_lockon_does_not_announce_all_clear():
    # The break is a deliberate hand-back, so the canned "all clear" return line
    # must NOT play (it would only play on a target that wandered off).
    announces: list[str] = []
    ctrl, rec = make_controller(consume=_scripted(None, "left"),
                                frames=[[FakeDetection("person", 0.9)]])
    ctrl.announce = announces.append
    ctrl.track_return_announce = "All clear. Returning to patrol."
    ctrl.step()  # lock on (the lock-on alert announce uses rec.noop above…
    announces.clear()  # …ignore it; we only care about the break step)
    ctrl.step()  # manual pan breaks the lock-on
    assert ctrl.tracking is False
    assert announces == []


def test_natural_lost_timeout_still_announces_all_clear():
    # The companion to the test above: a target that genuinely wanders off DOES
    # get the all-clear (announce=True is the default exit path), so the silent
    # break is specific to the manual interrupt, not a regression of the return.
    announces: list[str] = []
    ctrl, rec = make_controller(consume=lambda: None,
                                frames=[[FakeDetection("person", 0.9)], []])
    ctrl.announce = announces.append
    ctrl.track_return_announce = "All clear. Returning to patrol."
    ctrl.track_lost_k = 1
    ctrl.step()  # lock on
    announces.clear()
    ctrl.step()  # no match -> lost -> exit tracking WITH the all-clear
    assert ctrl.tracking is False
    assert announces == ["All clear. Returning to patrol."]


def test_no_pan_during_lockon_keeps_tracking():
    # With no pending request the lock-on is left untouched and tracking goes on.
    ctrl, rec = make_controller(
        consume=lambda: None,
        frames=[[FakeDetection("person", 0.9)], [FakeDetection("person", 0.9)]])
    ctrl.step()  # lock on
    ctrl.step()  # still sees the person -> keeps tracking
    assert ctrl.tracking is True
    assert ctrl.tracked_label == "person"


def test_unknown_direction_during_lockon_does_not_break():
    # An unrecognised direction is ignored (idx None) and tracking continues.
    ctrl, rec = make_controller(
        consume=_scripted(None, "sideways"),
        frames=[[FakeDetection("person", 0.9)], [FakeDetection("person", 0.9)]])
    ctrl.step()  # lock on
    ctrl.step()  # bad direction -> no break -> still tracking the person
    assert ctrl.tracking is True


def test_raising_hook_during_lockon_does_not_wedge_track():
    seen = {"n": 0}

    def hook():
        seen["n"] += 1
        if seen["n"] >= 2:  # raise only on the tracking-step read
            raise RuntimeError("bad contract")
        return None

    ctrl, rec = make_controller(
        consume=hook,
        frames=[[FakeDetection("person", 0.9)], [FakeDetection("person", 0.9)]])
    ctrl.step()  # lock on
    ctrl.step()  # hook raises -> swallowed -> tracking continues
    assert ctrl.tracking is True


# --------------------------------------------------------------------------
# Patrol layer — absolute ANGLE pan requests (WebUI slider)
# --------------------------------------------------------------------------


def test_yaw_extent_is_plan_half_range():
    ctrl, rec = make_controller(consume=None, yaw_extent=0.6)
    assert ctrl.yaw_extent == pytest.approx(0.6)


def test_current_yaw_none_until_first_pan():
    ctrl, rec = make_controller(consume=lambda: None)
    assert ctrl.current_yaw is None
    ctrl.step()
    assert ctrl.current_yaw == pytest.approx(rec.pans[-1])


def test_angle_request_pans_to_that_yaw():
    ctrl, rec = make_controller(consume=_one_shot(0.25), yaw_extent=0.6)
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(0.25)
    assert ctrl.current_yaw == pytest.approx(0.25)


def test_angle_request_zero_is_honoured_not_skipped():
    # 0.0 must drive a real pan to centre, not be read as "no request".
    ctrl, rec = make_controller(consume=_one_shot(0.0), yaw_extent=0.6)
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(0.0)


def test_angle_request_clamped_to_extent():
    # A yaw beyond the sweep extent is clamped, never commanded past the edge.
    ctrl, rec = make_controller(consume=_one_shot(1.0), yaw_extent=0.6)
    ctrl.step()
    assert rec.pans[-1] == pytest.approx(0.6)
    ctrl2, rec2 = make_controller(consume=_one_shot(-1.0), yaw_extent=0.6)
    ctrl2.step()
    assert rec2.pans[-1] == pytest.approx(-0.6)


def test_angle_request_one_shot_then_resumes_sweep():
    ctrl, rec = make_controller(consume=_scripted(0.25), yaw_extent=0.6)
    ctrl.step()  # pans to the angle
    assert rec.pans[-1] == pytest.approx(0.25)
    ctrl.step()  # no pending request -> ordinary sweep position (not the angle)
    assert rec.pans[-1] != pytest.approx(0.25)


def test_angle_request_during_lockon_breaks_tracking():
    ctrl, rec = make_controller(
        consume=_scripted(None, 0.3), yaw_extent=0.6,
        frames=[[FakeDetection("person", 0.9)]])
    ctrl.step()  # lock on
    assert ctrl.tracking is True
    ctrl.step()  # angle arrives during tracking -> breaks the lock-on
    assert ctrl.tracking is False
    ctrl.step()  # resumed sweep pans to the requested angle
    assert rec.pans[-1] == pytest.approx(0.3)


# --------------------------------------------------------------------------
# Route layer — POST /guard/pan
# --------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(server.app)


def test_route_writes_contract_for_each_direction(client, pan_path):
    for direction in ("left", "right", "center"):
        r = client.post("/guard/pan", json={"direction": direction})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ok"] is True
        assert body["direction"] == direction
        # the patrol-side contract now carries exactly that token
        assert lc.consume_pan_request() == direction


def test_route_case_insensitive_direction(client, pan_path):
    r = client.post("/guard/pan", json={"direction": "LEFT"})
    assert r.status_code == 200
    assert r.json()["direction"] == "left"
    assert lc.consume_pan_request() == "left"


def test_route_bad_direction_is_400_with_hint_and_writes_nothing(client, pan_path):
    r = client.post("/guard/pan", json={"direction": "up"})
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert "hint" in body
    # nothing queued for the patrol
    assert lc.read_pan_request() is None


def test_route_accepts_angle(client, pan_path):
    r = client.post("/guard/pan", json={"angle": 0.25})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["angle"] == pytest.approx(0.25)
    # the patrol-side contract carries the angle (as a float)
    assert lc.consume_pan_request() == pytest.approx(0.25)


def test_route_angle_zero_is_accepted(client, pan_path):
    r = client.post("/guard/pan", json={"angle": 0.0})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert lc.consume_pan_request() == 0.0


def test_route_angle_out_of_range_is_400(client, pan_path):
    r = client.post("/guard/pan", json={"angle": 99.0})
    assert r.status_code == 400
    body = r.json()
    assert body["ok"] is False
    assert "hint" in body
    assert lc.read_pan_request() is None


def test_route_neither_direction_nor_angle_is_400(client, pan_path):
    r = client.post("/guard/pan", json={})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert lc.read_pan_request() is None


def test_route_both_direction_and_angle_is_400(client, pan_path):
    r = client.post("/guard/pan", json={"direction": "left", "angle": 0.1})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert lc.read_pan_request() is None


def test_route_reports_engaged_state(client, pan_path):
    # idle -> engaged False + a note explaining the request waits for engage
    lc.write_guardian_state("IDLE", guard_mode_engaged=False)
    r = client.post("/guard/pan", json={"direction": "left"})
    body = r.json()
    assert body["engaged"] is False
    assert body["note"]
    lc.consume_pan_request()

    # engaged -> engaged True + no note
    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    r = client.post("/guard/pan", json={"direction": "right"})
    body = r.json()
    assert body["engaged"] is True
    assert body["note"] is None


def test_route_is_behind_family_tier(client):
    # The route shares the module-level _FAMILY dependency object with the rest
    # of the guard dashboard (loopback TestClient bypasses auth, so we assert on
    # the registered dependency rather than a 401).
    family_dep = server._FAMILY[0].dependency
    route = next(r for r in server.app.routes
                 if getattr(r, "path", "") == "/guard/pan")
    deps = [d.call for d in route.dependant.dependencies]
    assert family_dep in deps
    assert "POST" in route.methods


# --------------------------------------------------------------------------
# Template layer — guard.html renders the three buttons
# --------------------------------------------------------------------------


def test_guard_html_renders_pan_buttons_with_testids_and_disabled_when_idle(client):
    """Operating Mode Guard panel (legacy /guard redirects here)."""
    r = client.get("/guard")
    assert r.status_code == 200
    t = r.text
    for tid in ("guard-zone-controls", "guard-pan-left",
                "guard-pan-center", "guard-pan-right", "guard-pan-msg"):
        assert f'data-testid="{tid}"' in t, tid
    # disabled while not engaged
    assert "!guardEngaged" in t or "guardEngaged" in t
    # the wire lives in glance_mode.js since 6024d6c moved panel JS out-of-line
    js = (Path(__file__).resolve().parents[3]
          / "reachy_subconscious_expression_app/webui/static/glance_mode.js"
          ).read_text(encoding="utf-8")
    assert "/guard/pan" in js
    for d in ("'left'", "'center'", "'right'"):
        assert f"pan({d})" in t, d


def test_guard_html_renders_lockon_badge(client):
    r = client.get("/guard")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="guard-lockon"' in t
    assert "LOCKED ON" in t
    assert "locked_on" in t or "lockedOn" in t
    assert "tracked_label" in t or "trackedLabel" in t


def test_guard_html_renders_angle_slider(client):
    """Angle slider retired with tabless Guard; pan buttons cover left/center/right."""
    r = client.get("/guard")
    assert r.status_code == 200
    t = r.text
    assert 'data-testid="guard-zone-controls"' in t
    assert "pan('left')" in t
    js = (Path(__file__).resolve().parents[3]
          / "reachy_subconscious_expression_app/webui/static/glance_mode.js"
          ).read_text(encoding="utf-8")
    assert "/guard/pan" in js
