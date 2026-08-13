"""E2E for the M84 3D-head DATA PATH through the live server.

M84 poses the 3D widget's head link *directly* from a streamed ``head_pose``
(``{pos:[x,y,z], quat:[x,y,z,w]}``) instead of trying to drive the Stewart
neck's passive joints — the host daemon runs AnalyticalKinematics and never
emits the passive-joint solution, so the leg angles alone can't move the head
plate. This file asserts the *server-side half* of that path end-to-end:

    write_joint_positions(..., head_pose=...)            (writer)
      -> REACHY_JOINT_POSITIONS_FILE on disk
      -> read_joint_positions()                          (reader)
      -> state_source.signals_snapshot()["joint_positions"]
      -> pushed over the live WebSocket /ws/state as signals.joint_positions
      -> robot_3d.js consumes jp.head_pose / reparents xl_330  (shipped JS)

What is NOT assertable headlessly: the actual *pixels* — i.e. that WebGL
rotated the head mesh by the streamed quaternion. That needs a GPU + the
on-robot visual check. Here we assert the data reaches the browser intact and
that the consumer that animates it is actually shipped; the pixel-level
rotation is left to the on-robot visual inspection (see caveats).

Note on the route: the M49.4 GET /state aggregator (StateResponse) does NOT
carry signals.joint_positions — that block is surfaced via signals_snapshot()
over the WebSocket /ws/state. So the head_pose round-trip is asserted against
the real live WebSocket, which is the exact channel robot_3d.js subscribes to.
We additionally hit GET /glance?mode=puppet + the served /static/robot_3d.js
to prove the consumer ships (3D widget lives under Operating Mode → Puppet).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest


def _has_playwright_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    cache = Path.home() / ".cache" / "ms-playwright"
    if not cache.exists():
        return False
    return any(p.name.startswith("chromium") for p in cache.iterdir())


pytestmark = pytest.mark.skipif(
    not _has_playwright_browser(),
    reason="playwright + chromium headless-shell not installed",
)


# A distinctive synthetic head pose: non-identity quat + cm-scale offset, with
# values chosen so an exact float round-trip through JSON is unambiguous.
_HEAD = [0.10, -0.20, 0.30, 0.0, 0.0, 0.0]  # 6 head floats
_ANTENNAS = [0.40, -0.50]
_POS = [0.012, -0.034, 0.056]
_QUAT = [0.0, 0.7071067811865476, 0.0, 0.7071067811865476]  # ~90deg yaw


@pytest.fixture()
def hermetic_joints_file(tmp_path, monkeypatch):
    """Redirect the joint-positions contract to a per-test temp file so the
    test never touches /tmp/reachy-joint-positions.json on the host. The
    live_server runs in a daemon thread inside *this* process, so the env var
    is visible to joints_file() at request time.
    """
    target = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(target))
    return target


def _read_one_ws_signals(base_url: str) -> dict:
    """Open the live /ws/state once and return the first frame's `signals`
    block. Uses the *synchronous* websockets client (no asyncio.run) so it is
    robust even when Playwright's sync API has left a running event loop in the
    thread — and still exercises the real ASGI WebSocket stack uvicorn serves,
    the exact channel robot_3d.js subscribes to.
    """
    from websockets.sync.client import connect

    ws_url = base_url.replace("http://", "ws://").rstrip("/") + "/ws/state"
    with connect(ws_url, open_timeout=5.0) as ws:
        raw = ws.recv(timeout=5.0)
    return json.loads(raw)


def test_head_pose_round_trips_to_live_ws(live_server, hermetic_joints_file):
    """Assertion 1: a written snapshot that INCLUDES a head_pose surfaces over
    the live socket under signals.joint_positions, pos/quat surviving intact.
    """
    from reachy_subconscious_expression_app.subconscious import motor_state as ms

    # Sanity: the writer is honouring our hermetic env redirect.
    assert ms.joints_file() == hermetic_joints_file

    ok = ms.write_joint_positions(
        _HEAD, _ANTENNAS, head_pose={"pos": _POS, "quat": _QUAT}
    )
    assert ok is True
    assert hermetic_joints_file.exists()

    frame = _read_one_ws_signals(live_server)
    signals = frame["signals"]
    jp = signals["joint_positions"]
    assert jp is not None, "joint_positions absent from live WS frame"

    # The direct head-pose payload is present and round-trips exactly.
    assert "head_pose" in jp, f"head_pose missing from joint_positions: {jp}"
    hp = jp["head_pose"]
    assert hp["pos"] == pytest.approx(_POS)
    assert hp["quat"] == pytest.approx(_QUAT)

    # The legacy joint arrays also survive alongside the pose.
    assert jp["head"] == pytest.approx(_HEAD)
    assert jp["antennas"] == pytest.approx(_ANTENNAS)


def test_puppet_page_ships_direct_head_pose_consumer(live_server, page):
    """Assertion 2: GET /glance?mode=puppet serves 200 and the page wires in
    /static/robot_3d.js, whose served source contains the direct head-pose
    consumer — proving the code that animates the head from the streamed pose
    is actually shipped to the browser.
    """
    resp = page.goto(f"{live_server}/glance?mode=puppet")
    assert resp is not None and resp.status == 200
    html = page.content()
    assert "/static/robot_3d.js" in html, "puppet mode does not load robot_3d.js"

    # Fetch the served JS through the same stack (rides uvicorn, not the disk).
    js_resp = page.request.get(f"{live_server}/static/robot_3d.js")
    assert js_resp.status == 200, f"robot_3d.js served {js_resp.status}"
    js = js_resp.text()

    # The pose-handling path: it must read signals.joint_positions, branch on
    # head_pose, call applyHeadPose, and reparent the xl_330 head-plate link.
    # HEAD_Z_OFFSET lifts command-frame z=0 to kinematics home (0.177 m).
    assert "joint_positions" in js
    assert "head_pose" in js, "served JS lacks the head_pose consumer branch"
    assert "applyHeadPose" in js
    assert "xl_330" in js, "served JS lacks the xl_330 reparent target"
    assert "HEAD_Z_OFFSET" in js, "served JS lacks kinematics home height offset"


def test_snapshot_without_head_pose_is_backward_compatible(
    live_server, hermetic_joints_file
):
    """Assertion 3: a snapshot WITHOUT a head_pose still serializes + loads
    fine (key simply absent, no crash) and still reaches the live socket. This
    guards the older-watchdog fallback path (robot_3d.js then uses jp.head).
    """
    from reachy_subconscious_expression_app.subconscious import motor_state as ms

    ok = ms.write_joint_positions(_HEAD, _ANTENNAS)  # no head_pose kwarg
    assert ok is True

    # On-disk file has no head_pose key at all.
    on_disk = json.loads(hermetic_joints_file.read_text())
    assert "head_pose" not in on_disk
    assert on_disk["head"] == pytest.approx(_HEAD)

    # Direct reader is happy and likewise omits the key (no crash, no null).
    loaded = ms.read_joint_positions()
    assert loaded is not None
    assert "head_pose" not in loaded
    assert loaded["antennas"] == pytest.approx(_ANTENNAS)

    # And it still flows over the live socket with head_pose simply absent.
    frame = _read_one_ws_signals(live_server)
    jp = frame["signals"]["joint_positions"]
    assert jp is not None
    assert "head_pose" not in jp
    assert jp["head"] == pytest.approx(_HEAD)
