"""M41 — contract tests for the 3D Reachy Mini rendering in the Signals tab.

Covers:
  - vendored assets exist on disk (URDF + at least 5 STL meshes + JS libs)
  - HTTP routes serve the URDF + three.js bundle (200 + non-empty)
  - /ws/state payload includes a `joint_positions` field (None is OK when
    the watchdog isn't running)
  - signals.html includes the `<canvas id="reachy-3d">` element and the four
    script-tag entrypoints the page wires up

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
    assert URDF_PATH.exists(), f"URDF missing at {URDF_PATH}"
    body = URDF_PATH.read_text()
    # Must reference at least one mesh and the key drivable joints.
    assert "meshes/" in body
    assert 'joint name="stewart_1"' in body
    assert 'joint name="yaw_body"' in body
    assert 'joint name="left_antenna"' in body


def test_at_least_5_meshes_present_on_disk():
    assert MESHES_DIR.is_dir(), f"meshes dir missing at {MESHES_DIR}"
    stls = sorted(MESHES_DIR.glob("*.stl"))
    assert len(stls) >= 5, f"expected ≥5 STLs, found {len(stls)}"
    # And each is non-empty.
    for p in stls[:5]:
        assert p.stat().st_size > 0, f"empty STL: {p}"


def test_vendor_three_and_urdf_loader_present():
    """The four script-tag entrypoints exist plus the canonical files."""
    expected = [
        VENDOR / "three.min.js",
        VENDOR / "STLLoader.js",
        VENDOR / "urdf-loader.js",
        VENDOR / "three" / "three.module.min.js",
        VENDOR / "three" / "examples" / "jsm" / "loaders" / "STLLoader.js",
        VENDOR / "urdf-loader" / "URDFLoader.js",
        VENDOR / "urdf-loader" / "URDFClasses.js",
        VENDOR / "README.md",
    ]
    missing = [str(p) for p in expected if not p.exists()]
    assert not missing, f"missing vendored files: {missing}"


def test_robot_3d_js_present():
    p = STATIC / "robot_3d.js"
    assert p.exists()
    text = p.read_text()
    # Sanity — the joint-mapping must be there.
    assert "yaw_body" in text
    assert "stewart_1" in text
    assert "left_antenna" in text
    assert "right_antenna" in text


# --- 2. HTTP delivery ------------------------------------------------------


def test_static_urdf_returns_200(client):
    r = client.get("/static/robot-3d/reachy-mini.urdf")
    assert r.status_code == 200
    assert "<robot" in r.text


def test_static_three_min_js_returns_200(client):
    r = client.get("/static/vendor/three.min.js")
    assert r.status_code == 200
    # It's the re-export shim — body is short but non-empty.
    assert len(r.text) > 50


def test_static_three_module_min_js_returns_200(client):
    """The canonical ESM bundle (the shim re-exports from this path)."""
    r = client.get("/static/vendor/three/three.module.min.js")
    assert r.status_code == 200
    # 0.181 ESM bundle is ~350 KB; sanity-check it's substantial.
    assert len(r.content) > 100_000


def test_static_robot_3d_js_returns_200(client):
    r = client.get("/static/robot_3d.js")
    assert r.status_code == 200
    assert "/ws/state" in r.text


def test_a_few_meshes_served_via_static(client):
    """Pick five meshes by name from the on-disk dir and assert each serves."""
    names = [p.name for p in sorted(MESHES_DIR.glob("*.stl"))[:5]]
    assert len(names) == 5
    for name in names:
        r = client.get(f"/static/robot-3d/meshes/{name}")
        assert r.status_code == 200, f"{name} did not serve"
        assert len(r.content) > 0


# --- 3. /ws/state payload --------------------------------------------------


def test_signals_snapshot_includes_joint_positions_key():
    """The key is always present (M41); None when watchdog isn't running."""
    snap = src.signals_snapshot()
    assert "joint_positions" in snap


def test_signals_snapshot_joint_positions_none_when_file_absent(
    monkeypatch, tmp_path
):
    monkeypatch.setenv(
        "REACHY_JOINT_POSITIONS_FILE", str(tmp_path / "absent.json"),
    )
    snap = src.signals_snapshot()
    assert snap["joint_positions"] is None


def test_signals_snapshot_joint_positions_parsed_when_file_present(
    monkeypatch, tmp_path,
):
    """If the watchdog has published joints, they surface in the snapshot."""
    import time as _t
    path = tmp_path / "joints.json"
    payload = {
        "ts": _t.time(),
        "head": [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6],  # 7-tuple per SDK
        "antennas": [0.1, -0.1],
    }
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))

    snap = src.signals_snapshot()
    jp = snap["joint_positions"]
    assert jp is not None
    assert len(jp["head"]) == 7
    assert len(jp["antennas"]) == 2
    assert jp["head"][0] == pytest.approx(0.0)
    assert jp["antennas"][1] == pytest.approx(-0.1)


def test_signals_snapshot_joint_positions_corrupt_file_yields_none(
    monkeypatch, tmp_path,
):
    path = tmp_path / "joints.json"
    path.write_text("{not valid json,,")
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))
    snap = src.signals_snapshot()
    assert snap["joint_positions"] is None


# --- 4. Signals page HTML wiring ------------------------------------------


def test_signals_page_contains_canvas_and_script_tags(client):
    r = client.get("/signals")
    assert r.status_code == 200
    body = r.text
    # The canvas the JS targets:
    assert '<canvas id="reachy-3d"' in body
    # All four script-tag entrypoints listed in the task spec:
    assert "/static/vendor/three.min.js" in body
    assert "/static/vendor/STLLoader.js" in body
    assert "/static/vendor/urdf-loader.js" in body
    assert "/static/robot_3d.js" in body
    # Import map so the bare `import 'three'` inside the vendored ESM
    # files resolves in-browser without a bundler.
    assert "importmap" in body


# --- 5. motor_state joint-position contract --------------------------------


def test_write_then_read_joint_positions_roundtrip(monkeypatch, tmp_path):
    """Watchdog writes; signals reader sees the exact same values."""
    from reachy_subconscious_expression_app.subconscious import motor_state as ms

    path = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))

    head = [0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7]
    antennas = [-0.05, 0.05]
    assert ms.write_joint_positions(head, antennas) is True

    out = ms.read_joint_positions()
    assert out is not None
    assert out["head"] == head
    assert out["antennas"] == antennas
    assert isinstance(out["ts"], float)


# --- 6. head_pose direct-driving (the head-doesn't-move fix) ----------------


def test_write_read_roundtrip_includes_head_pose(monkeypatch, tmp_path):
    """The optional head_pose (pos+quat) survives the write→read roundtrip.

    This is the signal the 3D widget poses the head from directly, because the
    host daemon runs AnalyticalKinematics and never emits the Stewart passive
    joints that the raw leg angles would need to move the head plate.
    """
    from reachy_subconscious_expression_app.subconscious import motor_state as ms

    path = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))

    head = [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6]
    antennas = [0.0, 0.0]
    head_pose = {"pos": [-0.024, 0.001, -0.047], "quat": [0.0, 0.28, 0.0, 0.96]}
    assert ms.write_joint_positions(head, antennas, head_pose=head_pose) is True

    out = ms.read_joint_positions()
    assert out is not None
    assert "head_pose" in out
    assert out["head_pose"]["pos"] == pytest.approx(head_pose["pos"])
    assert out["head_pose"]["quat"] == pytest.approx(head_pose["quat"])


def test_head_pose_absent_when_not_supplied(monkeypatch, tmp_path):
    """Backward-compat: omitting head_pose leaves the key out entirely so old
    readers and the legacy leg-angle JS path are unaffected."""
    from reachy_subconscious_expression_app.subconscious import motor_state as ms

    path = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))
    assert ms.write_joint_positions([0.0] * 7, [0.0, 0.0]) is True

    out = ms.read_joint_positions()
    assert out is not None
    assert "head_pose" not in out


def test_signals_snapshot_surfaces_head_pose(monkeypatch, tmp_path):
    """When the watchdog publishes a head_pose, it reaches /ws/state signals."""
    import time as _t

    path = tmp_path / "joints.json"
    payload = {
        "ts": _t.time(),
        "head": [0.0, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6],
        "antennas": [0.0, 0.0],
        "head_pose": {"pos": [0.0, 0.0, 0.0], "quat": [0.0, 0.0, 0.0, 1.0]},
    }
    path.write_text(json.dumps(payload))
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))

    snap = src.signals_snapshot()
    jp = snap["joint_positions"]
    assert jp is not None
    assert "head_pose" in jp
    assert len(jp["head_pose"]["quat"]) == 4


def test_robot_3d_js_has_direct_head_pose_path():
    """The JS must read head_pose and pose the head link directly."""
    p = STATIC / "robot_3d.js"
    text = p.read_text()
    assert "head_pose" in text
    assert "applyHeadPose" in text
    # Reparents the head plate (xl_330) onto robotRoot for direct control.
    assert "xl_330" in text
    assert "attach" in text


def test_watchdog_read_head_pose_decomposes_matrix(monkeypatch):
    """_read_head_pose turns a 4x4 into {pos, quat}; missing getter → None.

    The daemon-euler fallback is pointed at an unroutable URL so the
    no-getter double deterministically yields None (no live-daemon dependency).
    """
    import numpy as np

    from reachy_subconscious_expression_app.subconscious import motor_watchdog as mw
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    # Kill the HTTP fallback for this unit so _NoPose is truly source-less.
    monkeypatch.setattr(mw, "DAEMON_STATE_URL", "http://127.0.0.1:1/api/state/full")
    monkeypatch.setattr(mw, "DAEMON_STATE_TIMEOUT_S", 0.01)

    class _NoPose:
        def get_current_joint_positions(self):
            return ([0.0] * 7, [0.0, 0.0])

    class _WithPose(_NoPose):
        def get_current_head_pose(self):
            m = np.eye(4)
            m[:3, 3] = [0.1, 0.2, 0.3]
            return m

    assert MotorWatchdog(_NoPose())._read_head_pose() is None
    # The SDK-only helper must also be None for the no-getter double.
    assert MotorWatchdog(_NoPose())._head_pose_from_sdk() is None

    hp = MotorWatchdog(_WithPose())._read_head_pose()
    assert hp is not None
    assert hp["pos"] == pytest.approx([0.1, 0.2, 0.3])
    # identity rotation → quaternion [0,0,0,1]
    assert hp["quat"] == pytest.approx([0.0, 0.0, 0.0, 1.0])


def test_euler_head_pose_to_pos_quat_known_value():
    """The daemon euler {x,y,z,roll,pitch,yaw} → {pos, quat} conversion.

    Uses the actual live pose observed on the robot (2026-06-05) and asserts
    the quaternion round-trips back to the same euler via scipy 'xyz'. This is
    the M84 fallback source: the daemon publishes head_pose ONLY as euler over
    HTTP on this deployment, so the watchdog derives pos+quat from it.
    """
    from scipy.spatial.transform import Rotation as R

    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        _euler_head_pose_to_pos_quat,
    )

    euler = {
        "x": -0.02395, "y": -5.698e-05, "z": -0.04700,
        "roll": 0.005971, "pitch": 0.560264, "yaw": 0.066496,
    }
    out = _euler_head_pose_to_pos_quat(euler)
    assert out is not None
    assert out["pos"] == pytest.approx([euler["x"], euler["y"], euler["z"]])
    assert len(out["quat"]) == 4
    # Quaternion must round-trip to the input euler (xyz intrinsic).
    back = R.from_quat(out["quat"]).as_euler("xyz")
    assert list(back) == pytest.approx(
        [euler["roll"], euler["pitch"], euler["yaw"]], abs=1e-5
    )
    # Identity euler → identity quaternion [0,0,0,1].
    ident = _euler_head_pose_to_pos_quat(
        {"x": 0.0, "y": 0.0, "z": 0.0, "roll": 0.0, "pitch": 0.0, "yaw": 0.0}
    )
    assert ident is not None
    assert ident["quat"] == pytest.approx([0.0, 0.0, 0.0, 1.0])


def test_euler_head_pose_to_pos_quat_bad_input_is_none():
    """Garbled / partial euler input never raises — yields None."""
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        _euler_head_pose_to_pos_quat,
    )

    assert _euler_head_pose_to_pos_quat(None) is None
    assert _euler_head_pose_to_pos_quat([1, 2, 3]) is None  # not a dict
    assert _euler_head_pose_to_pos_quat({"x": 0.0}) is None  # missing keys
    assert _euler_head_pose_to_pos_quat(
        {"x": "nan-ish", "y": 0, "z": 0, "roll": 0, "pitch": 0, "yaw": 0}
    ) is None  # unparseable value


def test_read_head_pose_falls_back_to_daemon_euler_when_sdk_absent(monkeypatch):
    """The M84 break + fix: SDK getter unavailable → derive pose from the
    daemon's euler HTTP endpoint so head_pose still reaches /state."""
    from reachy_subconscious_expression_app.subconscious import motor_watchdog as mw
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    class _NoPose:
        def get_current_joint_positions(self):
            return ([0.0] * 7, [0.0, 0.0])

    euler = {
        "x": 0.1, "y": 0.2, "z": 0.3,
        "roll": 0.0, "pitch": 0.0, "yaw": 0.0,
    }

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"head_pose": euler}

    captured = {}

    def _fake_get(url, timeout=None):
        captured["url"] = url
        captured["timeout"] = timeout
        return _Resp()

    import requests
    monkeypatch.setattr(requests, "get", _fake_get)

    hp = MotorWatchdog(_NoPose())._read_head_pose()
    assert hp is not None
    assert hp["pos"] == pytest.approx([0.1, 0.2, 0.3])
    assert hp["quat"] == pytest.approx([0.0, 0.0, 0.0, 1.0])
    # Hit the configured daemon URL with the short, non-blocking timeout.
    assert captured["url"] == mw.DAEMON_STATE_URL
    assert captured["timeout"] == mw.DAEMON_STATE_TIMEOUT_S


def test_read_head_pose_prefers_sdk_over_daemon(monkeypatch):
    """When the SDK 4x4 getter works, the daemon HTTP fallback is NOT used."""
    import numpy as np

    import requests
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    class _WithPose:
        def get_current_joint_positions(self):
            return ([0.0] * 7, [0.0, 0.0])

        def get_current_head_pose(self):
            m = np.eye(4)
            m[:3, 3] = [0.4, 0.5, 0.6]
            return m

    def _boom(*a, **k):  # must never be called
        raise AssertionError("daemon HTTP fallback used despite working SDK getter")

    monkeypatch.setattr(requests, "get", _boom)

    hp = MotorWatchdog(_WithPose())._read_head_pose()
    assert hp is not None
    assert hp["pos"] == pytest.approx([0.4, 0.5, 0.6])


def test_read_head_pose_safe_when_sdk_raises_and_daemon_down(monkeypatch):
    """Both sources fail (SDK getter raises like the live WS client, daemon
    unreachable) → None, never an exception. Backward-compatible: head_pose
    stays absent and the widget keeps its neutral pose."""
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    class _RaisingPose:
        def get_current_joint_positions(self):
            return ([0.0] * 7, [0.0, 0.0])

        def get_current_head_pose(self):
            # Mirrors the live WS client: assert _last_head_pose is not None.
            raise AssertionError("No head pose received yet.")

    def _boom(*a, **k):
        raise OSError("connection refused")

    import requests
    monkeypatch.setattr(requests, "get", _boom)

    # Should not raise; both sources exhausted → None.
    assert MotorWatchdog(_RaisingPose())._read_head_pose() is None


def test_tick_writes_head_pose_via_daemon_fallback(monkeypatch, tmp_path):
    """End-to-end through the watchdog tick: SDK getter absent, daemon euler
    present → write_joint_positions carries head_pose to the joints file, and
    read_joint_positions surfaces pos+quat. This is the exact publish path the
    /ws/state signal consumes."""
    from reachy_subconscious_expression_app.subconscious import motor_state as ms
    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    path = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(path))

    class _NoPose:
        def get_current_joint_positions(self):
            return ([0.0, 0.1, 0.2, 0.3, 0.4], [0.0, 0.0])

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"head_pose": {
                "x": 0.1, "y": 0.2, "z": 0.3,
                "roll": 0.0, "pitch": 0.0, "yaw": 0.0,
            }}

    import requests
    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())

    MotorWatchdog(_NoPose())._tick()

    out = ms.read_joint_positions()
    assert out is not None
    assert "head_pose" in out
    assert out["head_pose"]["pos"] == pytest.approx([0.1, 0.2, 0.3])
    assert out["head_pose"]["quat"] == pytest.approx([0.0, 0.0, 0.0, 1.0])


# --- 7. loading/unavailable overlay (UX pass) -------------------------------
# The #reachy-3d canvas used to render as a featureless black void until
# three.js + /ws/state delivered (and forever if either failed). The fix:
# a framed .r3d-panel wraps the canvas on BOTH pages that embed the widget,
# with a "3D view — connecting…" overlay that robot_3d.js hides on the
# first robot frame and swaps to "3D view unavailable" on failure. House
# JS-test convention: template render assertions + contract greps on the JS.


@pytest.mark.parametrize("path", ["/signals", "/overview"])
def test_3d_panel_and_overlay_markup(client, path):
    """Both embedding pages wrap the canvas in the framed panel + overlay."""
    r = client.get(path)
    assert r.status_code == 200
    html = r.text
    assert 'data-testid="r3d-panel"' in html
    assert 'data-testid="r3d-overlay"' in html
    # The element id robot_3d.js toggles, plus the connecting copy.
    assert 'id="reachy-3d-overlay"' in html
    assert "3D view" in html and "connecting" in html
    # Overlay sits INSIDE the panel, layered over the canvas: the canvas
    # appears between the panel opening and the overlay element.
    between = html.split('data-testid="r3d-panel"', 1)[1] \
                  .split('data-testid="r3d-overlay"', 1)[0]
    assert 'id="reachy-3d"' in between


def test_robot_3d_js_overlay_contract():
    """Contract greps: hide-on-first-frame hook + failure-path swap present."""
    text = (STATIC / "robot_3d.js").read_text()
    # The overlay element the JS drives.
    assert "reachy-3d-overlay" in text
    # Hide-on-first-frame hook (class toggle, not a render-logic change).
    assert "overlayHideFirstFrame" in text
    assert "r3d-hidden" in text
    # Failure path swaps the copy to the unavailable state.
    assert "overlayShowFailure" in text
    assert "3D view unavailable" in text
    assert "r3d-failed" in text
    # Wired into all three failure seams: init boot wrap, URDF load error,
    # WS error-before-frame (3 call sites + the function definition).
    assert text.count("overlayShowFailure(") >= 4


def test_robot_3d_js_hides_overlay_only_after_robot_frame():
    """The boot-time clear-color frame must NOT hide the overlay — only a
    frame rendered with the loaded robot counts (else the black void wins)."""
    text = (STATIC / "robot_3d.js").read_text()
    assert "if (robot) overlayHideFirstFrame()" in text


def test_style_css_frames_panel_and_overlay_states():
    """House CSS: framed card panel + the two overlay states exist and use
    the design tokens (no raw hex for the frame)."""
    css = (STATIC / "style.css").read_text()
    assert ".r3d-panel" in css
    assert ".r3d-overlay" in css
    assert ".r3d-overlay.r3d-hidden" in css
    assert ".r3d-overlay.r3d-failed" in css
    panel_rule = css.split(".r3d-panel {", 1)[1].split("}", 1)[0]
    assert "var(--border)" in panel_rule
    assert "var(--radius)" in panel_rule
    # Drag-to-orbit must keep working through the overlay.
    overlay_rule = css.split(".r3d-overlay {", 1)[1].split("}", 1)[0]
    assert "pointer-events: none" in overlay_rule
