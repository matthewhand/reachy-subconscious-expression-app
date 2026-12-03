"""Contract tests for the control router (/sleep, /wake, /control/*,
/simulate/*) — the operator surface.

Every route here SIGNALS the live processes through the shared file
contracts (`live_contracts.write_guardian_request` / the conv-inject
inbox); none of them may drive motors or the mic directly. These tests
pin the verb each route writes, the success/failure JSON shapes, and the
status codes — the parts a webui polish or router re-org can silently
break (exactly what happened to the e2e selectors on 2026-06-10).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.core import live_contracts, queue as queue_mod


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def verbs(monkeypatch):
    """Record every guardian-request verb written; default outcome ok."""
    written: list[tuple[str, str | None]] = []

    def fake_write(verb, arg=None):
        written.append((verb, arg))
        return True

    monkeypatch.setattr(live_contracts, "write_guardian_request", fake_write)
    return written


@pytest.fixture
def write_fails(monkeypatch):
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: False)


@pytest.fixture
def desires_path(tmp_path, monkeypatch):
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    return p


# ---- verb-writing routes: success shape + exact verb -----------------------


@pytest.mark.parametrize("path,verb,extra", [
    ("/sleep", live_contracts.VERB_SLEEP, {"action": "sleep"}),
    ("/wake", live_contracts.VERB_WAKE, {"action": "wake"}),
    ("/control/terminate_motors", live_contracts.VERB_KILL_MOTORS,
     {"verb": live_contracts.VERB_KILL_MOTORS}),
    ("/control/terminate_conversation", live_contracts.VERB_TERMINATE_CONV,
     {"verb": live_contracts.VERB_TERMINATE_CONV}),
    # Issue #54 — the explicit e-stop re-enable.
    ("/control/enable_motors", live_contracts.VERB_ENABLE_MOTORS,
     {"verb": live_contracts.VERB_ENABLE_MOTORS}),
    ("/guard/enter", live_contracts.VERB_ENTER_GUARD,
     {"verb": live_contracts.VERB_ENTER_GUARD}),
    ("/guard/exit", live_contracts.VERB_EXIT_GUARD,
     {"verb": live_contracts.VERB_EXIT_GUARD}),
])
def test_route_writes_exact_verb(client, verbs, path, verb, extra):
    r = client.post(path)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    for k, v in extra.items():
        assert body[k] == v
    assert [w[0] for w in verbs] == [verb]


def test_sleep_does_not_force_listening_on(client, verbs, monkeypatch):
    """POST /sleep must not flip the /listening master switch on (overnight deaf)."""
    from reachy_subconscious_expression_app.behaviours import listening
    calls = []
    monkeypatch.setattr(listening, "set_enabled", lambda v: calls.append(v))
    r = client.post("/sleep")
    assert r.status_code == 200
    assert calls == []


@pytest.mark.parametrize("path", [
    "/sleep", "/wake",
    "/control/terminate_motors", "/control/terminate_conversation",
    "/control/enable_motors",
    "/guard/enter", "/guard/exit",
])
def test_route_500s_when_contract_write_fails(client, write_fails, path):
    r = client.post(path)
    assert r.status_code == 500
    body = r.json()
    assert body["ok"] is False
    assert body["error"]


def test_sleep_echoes_reason(client, verbs):
    r = client.post("/sleep", data={"reason": "bedtime-test"})
    assert r.json()["reason"] == "bedtime-test"


# ---- /control/reset_head: enqueue-only sidecar ------------------------------


def test_reset_head_queues_neutral_pose_marker(client, desires_path):
    r = client.post("/control/reset_head")
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "action": "reset_head"}
    import json as _json
    from reachy_subconscious_expression_app.core.schema import MotionDesire
    lines = desires_path.read_text().splitlines()
    assert len(lines) == 1
    d = MotionDesire.model_validate(_json.loads(lines[0]))
    assert d.primitives == ["neutral_pose"]
    assert d.interruptible is True


def test_reset_head_500s_on_enqueue_failure(client, monkeypatch):
    def boom():
        raise OSError("disk full")
    monkeypatch.setattr(queue_mod, "DesiresQueue", boom)
    r = client.post("/control/reset_head")
    assert r.status_code == 500
    assert r.json()["ok"] is False


# ---- /simulate/wake ----------------------------------------------------------


def test_simulate_wake_passes_model_arg(client, verbs):
    r = client.post("/simulate/wake", data={"model": "okay_nabu"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "verb": live_contracts.VERB_SIMULATE_WAKE,
                        "model": "okay_nabu"}
    assert verbs == [(live_contracts.VERB_SIMULATE_WAKE, "okay_nabu")]


def test_simulate_wake_empty_model_becomes_none(client, verbs):
    r = client.post("/simulate/wake", data={"model": "   "})
    assert r.status_code == 200
    assert r.json()["model"] is None
    assert verbs == [(live_contracts.VERB_SIMULATE_WAKE, None)]


def test_simulate_wake_500s_when_write_fails(client, write_fails):
    r = client.post("/simulate/wake")
    assert r.status_code == 500


def test_simulate_wake_rejects_unknown_model(client, verbs):
    """Issue #149: /simulate/wake accepted model=you; unknown names are 400."""
    r = client.post("/simulate/wake", data={"model": "you"})
    assert r.status_code == 400, r.text
    body = r.json()
    assert body["ok"] is False
    assert "unknown" in body["error"].lower()
    assert verbs == []


def test_simulate_wake_still_accepts_okay_nabu_without_disk_models(
        client, verbs, monkeypatch):
    from reachy_subconscious_expression_app.wakewords import registry

    monkeypatch.setattr(registry, "list_models", lambda *a, **k: {})
    r = client.post("/simulate/wake", data={"model": "okay_nabu"})
    assert r.status_code == 200, r.text
    assert verbs == [(live_contracts.VERB_SIMULATE_WAKE, "okay_nabu")]


# ---- /simulate/text -----------------------------------------------------------


@pytest.fixture
def inject_spy(monkeypatch):
    calls: list[tuple[str, str]] = []
    from reachy_subconscious_expression_app.agents import completion_handler

    def fake_inject(text, role="user"):
        calls.append((text, role))

    monkeypatch.setattr(completion_handler, "_inject_into_live_conv", fake_inject)
    return calls


def test_simulate_text_injects_user_role_by_default(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "hello there robot"})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "role": "user", "chars": 17}
    assert inject_spy == [("hello there robot", "user")]


def test_simulate_text_system_role(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "context note here", "role": "SYSTEM"})
    assert r.status_code == 200
    assert r.json()["role"] == "system"
    assert inject_spy == [("context note here", "system")]


def test_simulate_text_unknown_role_falls_back_to_user(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "hello there robot", "role": "narrator"})
    assert r.json()["role"] == "user"


def test_simulate_text_rejects_empty(client, inject_spy):
    r = client.post("/simulate/text", data={"text": "   "})
    assert r.status_code == 400
    assert inject_spy == []


# ---- /look_at + /camera ----------------------------------------------------


def test_look_at_writes_verb_and_returns_accepted(client, verbs, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts as lc

    def _write(verb, arg=None):
        verbs.append((verb, arg))
        return True

    monkeypatch.setattr(lc, "write_guardian_request", _write)
    r = client.post("/look_at", json={"query": "robot tank"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["accepted"] is True
    assert body["status"] == "pending"
    assert body["query"] == "robot tank"
    assert body["poll"] == "/look_at"
    assert verbs == [(lc.VERB_LOOK_AT, "robot tank")]


def test_look_at_wait_polls_until_done(client, verbs, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts as lc

    def _write(verb, arg=None):
        verbs.append((verb, arg))
        lc.write_look_at_result({
            "ok": True, "reason": "centered", "status": "done",
            "query": arg, "bbox": [10, 20, 30, 40],
        })
        return True

    monkeypatch.setattr(lc, "write_guardian_request", _write)
    r = client.post("/look_at?wait=5", json={"query": "robot tank"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["reason"] == "centered"
    assert verbs == [(lc.VERB_LOOK_AT, "robot tank")]


def test_look_at_rejects_empty(client, verbs):
    r = client.post("/look_at", json={"query": "  "})
    assert r.status_code == 400
    assert r.json()["reason"] == "empty_query"
    assert verbs == []


def test_look_at_accepts_label_alias(client, verbs, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts as lc

    def _write(verb, arg=None):
        verbs.append((verb, arg))
        lc.write_look_at_result({"ok": False, "reason": "not_found", "query": arg})
        return True

    monkeypatch.setattr(lc, "write_guardian_request", _write)
    r = client.post("/look_at?wait=5", json={"label": "person"})
    assert r.status_code == 200
    assert r.json()["reason"] == "not_found"
    assert verbs == [(lc.VERB_LOOK_AT, "person")]


def test_look_at_500s_when_write_fails(client, write_fails):
    r = client.post("/look_at", json={"query": "tank"})
    assert r.status_code == 500
    assert r.json()["ok"] is False


def test_look_at_get_none(client):
    r = client.get("/look_at")
    assert r.status_code == 200
    assert r.json()["reason"] in ("none", "pending") or r.json().get("ok") is False


def test_camera_latest_404_when_empty(client, monkeypatch, tmp_path):
    monkeypatch.setattr(live_contracts, "read_live_guardian_state", lambda: {
        "state": "IDLE", "guard_mode_engaged": True,
    })
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "nope.jpg"))
    r = client.get("/camera/latest.jpg")
    assert r.status_code == 404


def test_camera_capture_writes_verb(client, verbs, tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import camera_stream
    monkeypatch.setattr(camera_stream, "CAMERA_STREAM_FILE", tmp_path / "camera-stream")
    monkeypatch.setattr(live_contracts, "read_live_guardian_state", lambda: {
        "state": "IDLE", "guard_mode_engaged": True,
    })
    r = client.post("/camera/capture")
    # timeout is ok in unit tests — guardian is not running
    assert r.status_code == 200
    assert verbs == [(live_contracts.VERB_CAPTURE, None)]
    assert r.json()["ok"] in (True, False)


def test_nudge_queues_pose_marker(client, desires_path, tmp_path, monkeypatch):
    pose_file = tmp_path / "nudge-pose.json"
    monkeypatch.setenv("REACHY_NUDGE_POSE_FILE", str(pose_file))
    import reachy_subconscious_expression_app.core.motor_nudge as mn
    monkeypatch.setattr(mn, "POSE_FILE", pose_file)
    r = client.post("/control/nudge", json={"joint": "head_yaw", "delta_deg": 5})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["action"] == "nudge"
    assert body["joint"] == "head_yaw"
    text = desires_path.read_text(encoding="utf-8")
    assert "nudge_pose" in text


def test_nudge_rejects_unknown_joint(client, verbs):
    r = client.post("/control/nudge", json={"joint": "stewart_1", "delta_deg": 5})
    assert r.status_code == 400
    assert verbs == []


def test_nudge_rejects_huge_delta(client, verbs):
    r = client.post("/control/nudge", json={"joint": "body_yaw", "delta_deg": 90})
    assert r.status_code == 400
    assert verbs == []


def test_nudge_rejects_both_or_neither(client, verbs):
    r = client.post("/control/nudge", json={"joint": "head_yaw"})
    assert r.status_code == 400
    r = client.post("/control/nudge", json={"joint": "head_yaw", "delta_deg": 5, "deg": 10})
    assert r.status_code == 400
    assert verbs == []


def test_nudge_absolute_queues_pose(client, desires_path, tmp_path, monkeypatch):
    pose_file = tmp_path / "nudge-pose.json"
    monkeypatch.setenv("REACHY_NUDGE_POSE_FILE", str(pose_file))
    import reachy_subconscious_expression_app.core.motor_nudge as mn
    monkeypatch.setattr(mn, "POSE_FILE", pose_file)
    r = client.post("/control/nudge", json={"joint": "antenna_left", "deg": 22})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["deg"] == 22
    assert body["pose"]["antenna_left"] == 22
    assert "nudge_pose" in desires_path.read_text(encoding="utf-8")


def test_control_pose_returns_limits(client, tmp_path, monkeypatch):
    pose_file = tmp_path / "nudge-pose.json"
    monkeypatch.setenv("REACHY_NUDGE_POSE_FILE", str(pose_file))
    import reachy_subconscious_expression_app.core.motor_nudge as mn
    monkeypatch.setattr(mn, "POSE_FILE", pose_file)
    r = client.get("/control/pose")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert "body_yaw" in body["pose"]
    assert "body_yaw" in body["live"]
    assert body["limits"]["head_yaw"]["min"] == -40.0


def test_simulate_text_500s_on_inject_failure(client, monkeypatch):
    from reachy_subconscious_expression_app.agents import completion_handler

    def boom(text, role="user"):
        raise OSError("inbox unwritable")

    monkeypatch.setattr(completion_handler, "_inject_into_live_conv", boom)
    r = client.post("/simulate/text", data={"text": "hello there robot"})
    assert r.status_code == 500

def test_camera_detections_empty_without_frame(client, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import live_contracts as lc
    from reachy_subconscious_expression_app.webui.routers import control as ctl
    from reachy_subconscious_expression_app.guard import settings as gs
    from reachy_subconscious_expression_app.behaviours import camera_stream
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "nope.jpg"))
    monkeypatch.setattr(gs, "express_on_detection", lambda: True)
    monkeypatch.setattr(camera_stream, "enabled", lambda: True)
    monkeypatch.setattr(ctl, "_fresh_gallery_detections", lambda now: None)
    ctl._overlay_cache["at"] = 0.0
    ctl._overlay_cache["payload"] = None
    r = client.get("/camera/detections")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["detections"] == []


def test_camera_detections_off_when_toggle_off(client, monkeypatch):
    from reachy_subconscious_expression_app.webui.routers import control as ctl
    from reachy_subconscious_expression_app.guard import settings as gs
    monkeypatch.setattr(gs, "express_on_detection", lambda: False)
    ctl._overlay_cache["at"] = 0.0
    ctl._overlay_cache["payload"] = None
    r = client.get("/camera/detections")
    assert r.status_code == 200
    assert r.json()["enabled"] is False
    assert r.json()["detections"] == []


def test_camera_detections_haar_disabled_skips_cv(client, monkeypatch, tmp_path):
    """#46: REACHY_CAMERA_DETECTIONS_HAAR=0 skips in-process Haar (gallery-only)."""
    from reachy_subconscious_expression_app.webui.routers import control as ctl
    from reachy_subconscious_expression_app.guard import settings as gs
    from reachy_subconscious_expression_app.behaviours import camera_stream

    monkeypatch.setenv("REACHY_CAMERA_DETECTIONS_HAAR", "0")
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "frame.jpg"))
    (tmp_path / "frame.jpg").write_bytes(b"\xff\xd8\xff\xd9")  # minimal jpeg-ish
    monkeypatch.setattr(gs, "express_on_detection", lambda: True)
    monkeypatch.setattr(camera_stream, "enabled", lambda: True)
    monkeypatch.setattr(ctl, "_fresh_gallery_detections", lambda now: None)
    # Fail loudly if Haar is invoked.
    monkeypatch.setattr(ctl, "_haar_live_detections",
                        lambda jpeg: pytest.fail("Haar must not run when disabled"))
    ctl._overlay_cache["at"] = 0.0
    ctl._overlay_cache["payload"] = None
    r = client.get("/camera/detections")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["detections"] == []
    assert body["via"] == "haar_disabled"
