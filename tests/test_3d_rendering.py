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


def test_watchdog_read_head_pose_decomposes_matrix():
    """_read_head_pose turns a 4x4 into {pos, quat}; missing getter → None."""
    import numpy as np

    from reachy_subconscious_expression_app.subconscious.motor_watchdog import (
        MotorWatchdog,
    )

    class _NoPose:
        def get_current_joint_positions(self):
            return ([0.0] * 7, [0.0, 0.0])

    class _WithPose(_NoPose):
        def get_current_head_pose(self):
            m = np.eye(4)
            m[:3, 3] = [0.1, 0.2, 0.3]
            return m

    assert MotorWatchdog(_NoPose())._read_head_pose() is None

    hp = MotorWatchdog(_WithPose())._read_head_pose()
    assert hp is not None
    assert hp["pos"] == pytest.approx([0.1, 0.2, 0.3])
    # identity rotation → quaternion [0,0,0,1]
    assert hp["quat"] == pytest.approx([0.0, 0.0, 0.0, 1.0])
