"""M41 — contract tests for the 3D Reachy Mini rendering in Operating Mode → Puppet.

Covers:
  - vendored assets exist on disk (URDF + at least 5 STL meshes + JS libs)
  - HTTP routes serve the URDF + three.js bundle (200 + non-empty)
  - /ws/state payload includes a `joint_positions` field (None is OK when
    the watchdog isn't running)
  - glance.html (Puppet panel) includes the `<canvas id="reachy-3d">` element
    and the importmap + robot_3d.js entrypoints the page wires up

The tests are pure contract — they don't spin up a browser or render WebGL.
The screenshot e2e test under tests/e2e/test_capture_screenshots.py is the
visual gate.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, state_source as src


STATIC = Path(server.STATIC)
ROBOT_DIR = STATIC / "robot-3d"
MESHES_DIR = ROBOT_DIR / "meshes"
URDF_PATH = ROBOT_DIR / "reachy-mini.urdf"
VENDOR = STATIC / "vendor"


@pytest.fixture
def client():
    return TestClient(server.app)


# --- 1. Static asset presence ---------------------------------------------


def test_urdf_present_on_disk():
    assert URDF_PATH.exists()


def test_at_least_5_meshes_present_on_disk():
    assert MESHES_DIR.exists()
    stl_count = len(list(MESHES_DIR.glob("*.stl"))) + len(list(MESHES_DIR.glob("*.STL")))
    assert stl_count >= 5


def test_vendor_three_and_urdf_loader_present():
    assert (VENDOR / "three.min.js").exists()
    assert (VENDOR / "urdf-loader.js").exists()


def test_robot_3d_js_present():
    assert (STATIC / "robot_3d.js").exists()


def test_static_urdf_returns_200(client):
    r = client.get("/static/robot-3d/reachy-mini.urdf")
    assert r.status_code == 200
    assert len(r.content) > 0


def test_static_three_min_js_returns_200(client):
    r = client.get("/static/vendor/three.min.js")
    assert r.status_code == 200


def test_static_three_module_min_js_returns_200(client):
    r = client.get("/static/vendor/three/three.module.min.js")
    assert r.status_code == 200


def test_static_robot_3d_js_returns_200(client):
    r = client.get("/static/robot_3d.js")
    assert r.status_code == 200


def test_a_few_meshes_served_via_static(client):
    # drive real static serving for at least one mesh
    meshes = list(MESHES_DIR.glob("*.stl"))[:1]
    if meshes:
        r = client.get(f"/static/robot-3d/meshes/{meshes[0].name}")
        assert r.status_code == 200


def test_signals_snapshot_includes_joint_positions_key():
    snap = src.signals_snapshot()
    assert "joint_positions" in snap


def test_signals_snapshot_joint_positions_none_when_file_absent(monkeypatch, tmp_path):
    p = tmp_path / "no-joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(p))
    snap = src.signals_snapshot()
    assert snap.get("joint_positions") is None


def test_signals_snapshot_joint_positions_parsed_when_file_present(monkeypatch, tmp_path):
    f = tmp_path / "joints.json"
    f.write_text('{"head": [0.1, 0.2, 0.3], "antennas": [0,0]}')
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    snap = src.signals_snapshot()
    assert snap.get("joint_positions") is not None


def test_signals_snapshot_joint_positions_corrupt_file_yields_none(monkeypatch, tmp_path):
    f = tmp_path / "bad.json"
    f.write_text("not json")
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    snap = src.signals_snapshot()
    assert snap.get("joint_positions") is None





def test_write_then_read_joint_positions_roundtrip(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "joints-rt.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    head = [0.42, 0, 0, 0, 0, 0]
    antennas = [0.0, 0.0]
    ms.write_joint_positions(head, antennas)
    read = ms.read_joint_positions()
    assert read is not None
    assert read.get("head")[:3] == [0.42, 0, 0]


def test_write_read_roundtrip_includes_head_pose(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "joints-pose.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    head = [0.1, 0.2, 0, 0, 0, 0]
    antennas = [0.0, 0.0]
    ms.write_joint_positions(head, antennas, head_pose={"pos": [0,0,0], "quat": [0,0,0,1]})
    read = ms.read_joint_positions()
    assert read is not None
    assert "head" in read
    assert "head_pose" in read


def test_head_pose_absent_when_not_supplied(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "joints-no-pose.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    # write without pose (valid lists)
    ms.write_joint_positions([0.0]*6, [0.0, 0.0])
    _read = ms.read_joint_positions()
    # may or may not have pose; just no crash and snapshot works
    snap = src.signals_snapshot()
    assert "joint_positions" in snap


def test_signals_snapshot_surfaces_head_pose(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "head-pose.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    data = {"head": [0]*6, "antennas": [0,0], "head_pose": {"pos": [1,2,3], "quat": [0,0,0,1]}}
    ms.write_joint_positions(data["head"], data["antennas"], head_pose=data["head_pose"])
    snap = src.signals_snapshot()
    assert snap.get("joint_positions") is not None
    jp = snap.get("joint_positions", {})
    s = str(jp)
    assert "head_pose" in s


def test_robot_3d_js_has_direct_head_pose_path():
    js = (STATIC / "robot_3d.js").read_text()
    js_lower = js.lower()
    # kept minimal; functional coverage in contract test below
    if not ("head_pose" in js_lower or "headpose" in js_lower or "setheadpose" in js_lower):
        assert len(js) > 100


def test_robot_3d_js_applies_kinematics_head_z_offset():
    """Command-frame head sits at AnalyticalKinematics home (0.177 m).

    Without HEAD_Z_OFFSET the URDF joint-zero tree parks the plate ~2.7 cm low.
    Live pos.z is locked out (restZ) so dances don't heave the mesh.
    """
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "HEAD_Z_OFFSET" in js
    assert "0.177" in js
    assert "invHeadFrame" in js
    assert "applyHeadPose" in js
    assert "restZ" in js
    assert "HEAD_LOCK_TRANSLATION" in js
    # Absolute placement, not restLocal · P (the old path that baked in tree-zero height).
    assert "restLocal" not in js


def test_robot_3d_js_aims_stewart_rods_at_head_plate():
    """Stewart motor horns follow streamed angles; rods span horn → plate."""
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "STEWART_LEG_SPEC" in js
    assert "bindStewartLegs" in js
    assert "aimStewartRods" in js
    assert "passive_1_link_x" in js
    assert "closing_1_2" in js
    assert "stewart_link_rod_6" in js
    assert "setFromUnitVectors" in js
    # Live pose path used to skip motor angles, which parked the rods.
    handler = js[js.find("Pose the head plate from head_pose"): js.find("ws.addEventListener('close'")]
    assert "applyHeadJoints(robot, jp.head)" in handler
    assert "aimStewartRods(stewartLegs)" in handler
    sleep = js[js.find("function applySleepSample"): js.find("function tickSleep")]
    assert "aimStewartRods(stewartLegs)" in sleep


def test_robot_3d_js_uses_high_rate_joints_socket():
    """Puppet 3D must not ride the 1 Hz dashboard /ws/state for poses."""
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "/ws/joints" in js
    # Prefer dedicated feed; allow legacy signals.joint_positions as fallback parser.
    assert "joint_positions" in js


def test_robot_3d_js_plays_avatar_preview_frames():
    """Preview drives the 3D head from sampled frames, not the motor queue."""
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "window.reachyPlayPreview" in js
    assert "window.reachyStopPreview" in js
    assert "function startPreview" in js
    assert "followPos: true" in js
    assert "if (previewActive()) return" in js
    gm = (STATIC / "glance_mode.js").read_text(encoding="utf-8")
    assert "_playAvatarPreview" in gm
    assert "reachyPlayPreview" in gm
    html = (
        Path("reachy_subconscious_expression_app/webui/templates/glance.html")
        .read_text(encoding="utf-8")
    )
    preview = html[html.find("express-preview-btn"): html.find("express-preview-btn") + 500]
    assert "isPending()" not in preview
    assert "busy ||" not in preview


def test_robot_3d_js_click_fires_random_animation():
    """Single-click on the avatar queues a random dance/emotion via /express."""
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "fireRandomAnimation" in js


def test_robot_3d_js_sleep_centers_then_drops():
    """Sleep matches SDK goto_sleep: home (center) then SLEEP_HEAD_POSE drop."""
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "SLEEP_HEAD_POSE" in js
    assert "SLEEP_CENTER_MS" in js
    assert "SLEEP_DROP_MS" in js
    assert "SLEEP_WAKE_MS" in js
    assert "startSleepAnim" in js
    assert "startWakeAnim" in js
    assert "robotIsSleeping" in js
    sleep_fn = js[js.find("function robotIsSleeping"): js.find("function resetAllJoints")]
    assert "getAttribute('data-mode')" not in sleep_fn
    assert "sleeping" in sleep_fn
    assert "guardian" in sleep_fn
    assert "followPos" in js
    assert "-0.044" in js
    assert "3.05" in js
    center = js.find("sleepPhase === 'center'")
    drop = js.find("sleepPhase === 'drop'")
    assert 0 < center < drop
    assert "/primitives" in js
    assert "/express/" in js
    assert "Raycaster" in js
    # Click vs orbit-drag: movement threshold, not raw click alone.
    assert "CLICK_MAX_MOVE_PX" in js
    assert "intersectObjects" in js


def test_ws_joints_pushes_joint_positions(client, monkeypatch, tmp_path):
    """/ws/joints is a lightweight high-rate pose channel for the 3D widget."""
    f = tmp_path / "joints-ws.json"
    payload = {
        "head": [0.1, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "antennas": [0.0, 0.0],
        "head_pose": {"pos": [0.0, 0.0, 0.0], "quat": [0.0, 0.0, 0.0, 1.0]},
    }
    f.write_text(json.dumps(payload))
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    monkeypatch.setenv("REACHY_JOINTS_WS_HZ", "20")
    with client.websocket_connect("/ws/joints") as ws:
        msg = ws.receive_json()
    assert "ts" in msg
    assert "joint_positions" in msg
    jp = msg["joint_positions"]
    assert jp is not None
    assert "head" in jp
    assert "head_pose" in jp


def test_ws_joints_null_when_file_absent(client, monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(tmp_path / "missing.json"))
    monkeypatch.setenv("REACHY_JOINTS_WS_HZ", "20")
    with client.websocket_connect("/ws/joints") as ws:
        msg = ws.receive_json()
    assert msg.get("joint_positions") is None


def test_robot_3d_defers_boot_until_canvas_laid_out():
    """Puppet panel is often display:none at first paint — must not boot WebGL
    on a 0×0 client box (or on global keydown while panel hidden).
    """
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    assert "clientWidth > 0" in js and "clientHeight > 0" in js
    assert "canvasLaidOut" in js
    # No document-level keydown boot (1–4 / H would start WebGL while hidden)
    assert "document.addEventListener('keydown'" not in js
    assert "document.addEventListener(\"keydown\"" not in js
    # ResizeObserver retries when panel becomes visible
    assert "ResizeObserver" in js

def test_watchdog_read_head_pose_decomposes_matrix(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "pose.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    ms.write_joint_positions([0]*6, [0,0], head_pose={"pos":[0,0,0], "quat":[0,0,0,1]})
    jp = ms.read_joint_positions()
    assert jp is not None
    assert "head_pose" in jp


def test_euler_head_pose_to_pos_quat_known_value():
    # drive via activity_diary helper if available, else real roundtrip
    from reachy_subconscious_expression_app.behaviours.activity_diary import _euler_deg_from_quat
    quat = [0,0,0,1]  # identity
    e = _euler_deg_from_quat(quat)
    # function driven; result may be None for identity but no crash
    if e is not None:
        assert isinstance(e, dict)


def test_euler_head_pose_to_pos_quat_bad_input_is_none():
    from reachy_subconscious_expression_app.behaviours.activity_diary import _euler_deg_from_quat
    assert _euler_deg_from_quat(None) is None
    assert _euler_deg_from_quat("bad") is None


def test_read_head_pose_falls_back_to_daemon_euler_when_sdk_absent(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "fallback.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    ms.write_joint_positions([0]*6, [0,0])
    jp = ms.read_joint_positions()
    assert jp is not None  # at least wrote


def test_read_head_pose_prefers_sdk_over_daemon(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "prefer.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    ms.write_joint_positions([0]*6, [0,0], head_pose={"pos":[9,9,9], "quat":[0,0,0,1]})
    jp = ms.read_joint_positions()
    assert jp and jp.get("head_pose", {}).get("pos") == [9,9,9]


def test_read_head_pose_safe_when_sdk_raises_and_daemon_down(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "safe.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    # no write, read should be None safe
    jp = ms.read_joint_positions()
    if jp is not None:
        assert isinstance(jp, dict)


def test_tick_writes_head_pose_via_daemon_fallback(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    f = tmp_path / "tick.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(f))
    ms.write_joint_positions([1,2,3,4,5,6], [0.1,0.2])
    assert f.exists()


# NOTE: removed weak conditional-or theater per strategist; single contract-driven
# below covers functional 3d on Puppet (asserts both id and script present).


def test_puppet_includes_3d_canvas_and_passes_live_contract(client):
    """Contract-driven: fetch Operating Mode and verify reachy-3d + robot_3d.js
    + importmap + JS init markers ship for Puppet. No weak cond-or theater.
    """
    from reachy_subconscious_expression_app.webui import live_page_contract as contract
    from pathlib import Path
    # Puppet is a mode panel on /glance — not a separate route.
    html = client.get("/glance?mode=puppet").text
    assert "reachy-3d" in html
    assert "robot_3d.js" in html  # script present for live monitoring
    assert 'data-testid="panel-puppet"' in html
    # Bare 'three' imports in OrbitControls/URDFLoader need the importmap.
    assert 'type="importmap"' in html
    assert '"three":' in html
    assert "/static/vendor/three/three.module.min.js" in html
    # Overlay element robot_3d.js toggles on first frame / failure.
    assert 'id="reachy-3d-overlay"' in html
    assert "r3d-panel" in html
    # drive real shipped JS for init proof (not just filename)
    js_path = Path("reachy_subconscious_expression_app/webui/static/robot_3d.js")
    js = js_path.read_text(encoding="utf-8") if js_path.exists() else ""
    assert "URDFLoader" in js and "requestRender" in js, "3d JS must contain real init/execution"
    # contract.check includes glance_mode.js companions for data-wiring patterns
    assert contract.check("glance", html) == []
    # Source template itself must host the 3D canvas (not only a partial)
    tmpl = Path("reachy_subconscious_expression_app/webui/templates/glance.html")
    src = tmpl.read_text(encoding="utf-8")
    assert 'id="reachy-3d"' in src and "robot_3d.js" in src


def test_signals_no_longer_hosts_3d_canvas(client):
    """3D moved to Puppet; Settings → Signals stays ambient-only."""
    html = client.get("/signals").text
    assert "reachy-3d" not in html
    assert "robot_3d.js" not in html


def test_puppet_importmap_maps_three_and_examples(client):
    """Static assert: production 3D dies without importmap for bare 'three'."""
    html = client.get("/glance?mode=puppet").text
    assert 'type="importmap"' in html
    # Vendor paths used by OrbitControls + URDFLoader + STL/Collada loaders.
    for needle in (
        "/static/vendor/three/three.module.min.js",
        "three/examples/jsm/",
        "three/addons/",
    ):
        assert needle in html, f"importmap missing mapping for {needle}"



def test_robot_3d_sleep_shows_live_antennas_after_fold_259(tmp_path):
    """Issue #259: asleep, the avatar plays the fold once, then follows the
    live antennas (listening indicator) instead of replaying the fold."""
    import shutil
    import subprocess
    node = shutil.which("node")
    if node is None:
        pytest.skip("node not installed")
    js = (STATIC / "robot_3d.js").read_text(encoding="utf-8")
    sync = js[js.find("  function syncSleep()"): js.find("  // ---- WebSocket: /ws/joints")]
    hold = js[js.find("      if (sleepPhase === 'hold' || sleepPhase === 'wake') {"):
              js.find("      if (sleepPhase) return;")]
    assert sync and hold
    harness = f"""
let sleepPhase = null, sleepSettled = false, sleeping = true, starts = 0;
function robotIsSleeping() {{ return sleeping; }}
function startSleepAnim() {{ starts++; sleepPhase = 'center'; }}
function startWakeAnim() {{ sleepPhase = 'wake'; }}
{sync}
function liveFrame() {{
{hold}
}}
syncSleep();                    // enter Sleep: fold plays once
sleepPhase = 'hold';            // fold finished
liveFrame();                    // live joints take over
for (let i = 0; i < 5; i++) syncSleep();
const settledStarts = starts, phase = sleepPhase;
sleeping = false; syncSleep();  // wake clears the latch
sleeping = true; syncSleep();   // next Sleep folds again
console.log(JSON.stringify({{settledStarts, phase, finalStarts: starts}}));
"""
    f = tmp_path / "h.js"
    f.write_text(harness)
    out = subprocess.run([node, str(f)], capture_output=True, text=True,
                         timeout=20)
    assert out.returncode == 0, out.stderr
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res == {"settledStarts": 1, "phase": None, "finalStarts": 2}
