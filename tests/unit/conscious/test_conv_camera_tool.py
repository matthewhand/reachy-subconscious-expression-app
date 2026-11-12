"""Contract tests for M85 — give the folded conv model a working ``camera`` tool.

The vendor ``camera`` tool reads frames from ``deps.camera_worker``, which is
``None`` when conv runs folded/headless, so it always answers "Camera worker not
available". M85 REPLACES conv's ``camera`` entry with one that reads a frame from
the SHARED robot's media and returns ``{"b64_im": <base64 jpeg>}`` under the same
name ``camera`` — so the realtime backend's input_image injection fires and the
model sees the picture. ``install_camera_tool`` / ``remove_camera_tool`` swap and
restore exactly the two registry globals, mirroring M79/M81/M83.

We stub a fake ``core_tools`` module (with a pre-existing broken ``camera``
entry, as the real registry has) so these tests don't need the conv app, and a
fake robot whose ``media.get_frame()`` returns a small ndarray.
"""

from __future__ import annotations

import asyncio
import sys
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conscious import conv_camera_tool
from reachy_subconscious_expression_app.conscious.conv_camera_tool import (
    CAMERA_TOOL_NAME,
    ConvCameraTool,
)


# ---- fakes ---------------------------------------------------------------


def _fake_robot(frame):
    """A robot stub whose ``media.get_frame()`` returns ``frame``."""
    media = types.SimpleNamespace(get_frame=lambda: frame)
    return types.SimpleNamespace(media=media)


def _fake_encode(_frame) -> str:
    """Stand-in for the real JPEG encoder; avoids the av/PyAV dependency."""
    return "ZmFrZS1qcGVn"  # base64("fake-jpeg")


def _tool(frame, encode=_fake_encode) -> ConvCameraTool:
    return ConvCameraTool(_fake_robot(frame), encode=encode)


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module.

    Pre-seeds a broken ``camera`` entry + spec, exactly as the real folded
    registry has, so install must OVERRIDE it and remove must RESTORE it.
    """
    broken_camera = object()  # the vendor camera tool we expect to be saved
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": broken_camera, "do_nothing": object()}
    core.ALL_TOOL_SPECS = [
        {"name": "camera", "description": "broken vendor camera"},
        {"name": "do_nothing"},
    ]
    core._broken_camera = broken_camera  # handle for assertions
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


# ---- tool behaviour ------------------------------------------------------


def test_tool_returns_b64_im_for_a_frame():
    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    out = asyncio.run(_tool(frame)(None, question="what do you see?"))
    assert out["ok"] is True
    assert out["b64_im"] == "ZmFrZS1qcGVn"
    # echoes the question back for the model's tool-output context
    assert out["question"] == "what do you see?"
    # NOT an error result
    assert "error" not in out


def test_tool_returns_error_for_none_frame():
    out = asyncio.run(_tool(None)(None, question="look"))
    assert out == {"error": "no frame"}


def test_tool_returns_error_when_getter_raises():
    def _boom():
        raise RuntimeError("camera offline")

    robot = types.SimpleNamespace(media=types.SimpleNamespace(get_frame=_boom))
    # _default_frame_getter swallows the getter error and yields None -> "no frame".
    out = asyncio.run(ConvCameraTool(robot, encode=_fake_encode)(None, question="x"))
    assert out == {"error": "no frame"}


def test_tool_returns_error_when_encode_raises():
    def _bad_encode(_frame):
        raise ValueError("encode failed")

    frame = np.zeros((4, 4, 3), dtype=np.uint8)
    out = asyncio.run(_tool(frame, encode=_bad_encode)(None, question="x"))
    assert out["error"]
    assert "b64_im" not in out


def test_tool_handles_missing_question_gracefully():
    frame = np.zeros((2, 2, 3), dtype=np.uint8)
    out = asyncio.run(_tool(frame)(None))  # no question kwarg
    assert out["ok"] is True
    assert out["question"] == ""


def test_tool_ignores_conv_deps_and_uses_shared_robot():
    """The handler must read from the captured shared robot, not from ``deps``
    (whose camera_worker is None when folded)."""
    frame = np.full((3, 3, 3), 7, dtype=np.uint8)
    bogus_deps = types.SimpleNamespace(camera_worker=None)
    out = asyncio.run(_tool(frame)(bogus_deps, question="hi"))
    assert out["b64_im"] == "ZmFrZS1qcGVn"


def test_tool_uses_real_encoder_on_tiny_frame():
    """End-to-end through the real ``encode_bgr_frame_as_jpeg`` on a tiny frame
    (cheap). Requires the vendor camera encoder and PyAV."""
    pytest.importorskip("av")
    pytest.importorskip("reachy_mini_conversation_app.camera_frame_encoding")
    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    # No encode override -> real _encode_frame_b64 path.
    out = asyncio.run(ConvCameraTool(_fake_robot(frame))(None, question="what?"))
    assert out["ok"] is True
    import base64

    raw = base64.b64decode(out["b64_im"])
    assert raw[:2] == b"\xff\xd8"  # JPEG SOI marker -> a real JPEG was produced


def test_spec_keeps_camera_name_and_function_shape():
    spec = ConvCameraTool(_fake_robot(None)).spec()
    assert spec["type"] == "function"
    # Name MUST stay "camera" so the realtime input_image injection fires.
    assert spec["name"] == "camera" == CAMERA_TOOL_NAME
    assert spec["parameters"]["type"] == "object"
    assert "question" in spec["parameters"]["properties"]


# ---- install / remove ----------------------------------------------------


def test_install_overrides_camera_in_both_globals(fake_core):
    frame = np.zeros((2, 2, 3), dtype=np.uint8)
    token = conv_camera_tool.install_camera_tool(_fake_robot(frame))
    assert token is not None
    # The "camera" entry is now OUR tool, not the broken vendor object.
    assert isinstance(fake_core.ALL_TOOLS["camera"], ConvCameraTool)
    assert fake_core.ALL_TOOLS["camera"] is not fake_core._broken_camera
    # Exactly one camera spec, and it's ours (our description).
    cam_specs = [s for s in fake_core.ALL_TOOL_SPECS if s["name"] == "camera"]
    assert len(cam_specs) == 1
    assert cam_specs[0]["description"] != "broken vendor camera"
    # Untouched neighbour survives.
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_original_broken_camera(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_camera_tool.install_camera_tool(_fake_robot(None))
    conv_camera_tool.remove_camera_tool(token)
    # The broken vendor camera is back exactly as before.
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOLS["camera"] is fake_core._broken_camera
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_camera_tool.install_camera_tool(_fake_robot(None))
    conv_camera_tool.install_camera_tool(_fake_robot(None))  # second over first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count("camera") == 1
    # Restoring the first token yields the original (broken-camera) registry.
    conv_camera_tool.remove_camera_tool(t1)
    assert fake_core.ALL_TOOLS["camera"] is fake_core._broken_camera


def test_installed_tool_is_dispatchable(fake_core):
    """The instance placed in ALL_TOOLS is awaitable like conv's dispatcher
    expects: ``await ALL_TOOLS[name](deps, **args)``."""
    frame = np.zeros((2, 2, 3), dtype=np.uint8)
    tool = ConvCameraTool(_fake_robot(frame), encode=_fake_encode)
    conv_camera_tool.install_camera_tool(_fake_robot(frame), tool=tool)
    looked_up = fake_core.ALL_TOOLS["camera"]
    out = asyncio.run(looked_up(None, question="describe"))
    assert out["b64_im"] == "ZmFrZS1qcGVn"
    assert out["ok"] is True


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_camera_tool.install_camera_tool(_fake_robot(None)) is None


def test_remove_with_none_token_leaves_registry_untouched(fake_core):
    """remove(None) — nothing was installed — is a clean no-op: it must not
    raise AND must not mutate the existing tool registry."""
    before = dict(fake_core.ALL_TOOLS)
    conv_camera_tool.remove_camera_tool(None)
    assert fake_core.ALL_TOOLS == before
