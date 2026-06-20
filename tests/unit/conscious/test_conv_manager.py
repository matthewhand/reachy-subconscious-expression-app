"""M62 — ConvManager: motor-free conv driver on a shared connection."""

from __future__ import annotations

import threading
import types
from unittest.mock import MagicMock

from reachy_subconscious_expression_app.conscious.conv_manager import (
    ConvManager,
    _NoopHeadWobbler,
    _SharedRobotProxy,
)
from reachy_subconscious_expression_app.conscious.movement_bridge import (
    ConvMovementBridge,
)


# ---- shared-robot proxy ---------------------------------------------------

def _fake_robot():
    robot = MagicMock()
    robot.client = MagicMock()
    robot.media = MagicMock()
    return robot


def test_proxy_suppresses_disconnect_and_media_close():
    robot = _fake_robot()
    proxy = _SharedRobotProxy(robot)
    proxy.client.disconnect()
    proxy.media.close()
    robot.client.disconnect.assert_not_called()
    robot.media.close.assert_not_called()


def test_proxy_delegates_everything_else():
    robot = _fake_robot()
    robot.play_move.return_value = "ok"
    proxy = _SharedRobotProxy(robot)
    assert proxy.play_move("m") == "ok"
    robot.play_move.assert_called_once_with("m")
    # client/media non-suppressed methods still delegate.
    proxy.media.push_audio_sample([1, 2])
    robot.media.push_audio_sample.assert_called_once_with([1, 2])
    proxy.client.get_status()
    robot.client.get_status.assert_called_once()


# ---- no-op head wobbler ---------------------------------------------------

def test_noop_head_wobbler_swallows_calls():
    hw = _NoopHeadWobbler(set_speech_offsets=lambda *a: None)
    hw.start()
    hw.stop()
    # arbitrary unknown method -> harmless no-op
    assert hw.some_future_method(1, 2, x=3) is None


# ---- ConvManager.run patching ---------------------------------------------

def _conv_doubles():
    """Build stand-in conv modules with patchable MovementManager/HeadWobbler."""
    moves = types.SimpleNamespace(MovementManager=MagicMock(name="RealMM"))
    hw = types.SimpleNamespace(HeadWobbler=MagicMock(name="RealHW"))
    return moves, hw


def test_run_patches_then_restores_and_bridges(monkeypatch):
    moves, hw = _conv_doubles()
    orig_mm = moves.MovementManager
    orig_hw = hw.HeadWobbler
    captured = {}

    def fake_conv_run(args, robot=None, app_stop_event=None,
                      settings_app=None, instance_path=None):
        # Inside the conv run, the patched constructors are live.
        captured["mm_is_patched"] = moves.MovementManager is not orig_mm
        captured["hw_is_patched"] = hw.HeadWobbler is _NoopHeadWobbler
        captured["args"] = args
        captured["robot"] = robot
        # Conv builds its movement manager + head wobbler.
        mm = moves.MovementManager(current_robot=robot, camera_worker=None)
        wob = hw.HeadWobbler(set_speech_offsets=mm.set_speech_offsets)
        wob.start()
        captured["mm"] = mm

    q = MagicMock()
    mgr = ConvManager(reachy=_fake_robot(), queue=q)
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []  # M20: skip heavy vendor imports
    mgr.run()

    # While running, constructors were swapped.
    assert captured["mm_is_patched"] is True
    assert captured["hw_is_patched"] is True
    # Our bridge was handed to conv in place of the real MovementManager.
    assert isinstance(captured["mm"], ConvMovementBridge)
    assert mgr.bridge is captured["mm"]
    # Args are headless + motor-free.
    assert captured["args"].no_camera is True
    assert captured["args"].gradio is False
    # Robot was the suppressing proxy, not the raw robot.
    assert isinstance(captured["robot"], _SharedRobotProxy)
    # After run(), originals restored even though we mutated them.
    assert moves.MovementManager is orig_mm
    assert hw.HeadWobbler is orig_hw


def test_run_restores_on_conv_exception(monkeypatch):
    moves, hw = _conv_doubles()
    orig_mm = moves.MovementManager
    orig_hw = hw.HeadWobbler

    def boom(*a, **k):
        raise RuntimeError("conv blew up")

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (boom, moves, hw)
    mgr._load_handler_modules = lambda: []  # M20: skip heavy vendor imports
    try:
        mgr.run()
    except RuntimeError:
        pass
    assert moves.MovementManager is orig_mm
    assert hw.HeadWobbler is orig_hw


def test_stop_event_is_passed_through():
    moves, hw = _conv_doubles()
    ev = threading.Event()
    seen = {}

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        seen["ev"] = app_stop_event

    mgr = ConvManager(reachy=_fake_robot(), stop_event=ev)
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []  # M20: skip heavy vendor imports
    mgr.run()
    assert seen["ev"] is ev


def test_mcp_tools_installed_after_guide_and_removed_first(monkeypatch):
    """M97 — install_mcp_tools runs AFTER install_guide_tool, and
    remove_mcp_tools runs FIRST in the finally (its teardown — sessions + uvx
    subprocesses — is the heaviest, so it must unwind before anything else)."""
    import reachy_subconscious_expression_app.conscious.conv_manager as cm

    order = []

    def rec(label):
        def _fn(*a, **k):
            order.append(label)
            return f"{label}-token"
        return _fn

    # Stub every seam install/remove to record order. We only assert the
    # relative positions of the guide / MCP / prompt seams.
    monkeypatch.setattr(cm, "install_transcript_tap", rec("install_transcript"))
    monkeypatch.setattr(cm, "install_inject_reader", rec("install_inject"))
    monkeypatch.setattr(cm, "strip_motion_tools", rec("install_strip"))
    monkeypatch.setattr(cm, "install_sleep_tool", rec("install_sleep"))
    monkeypatch.setattr(cm, "install_agent_tool", rec("install_agent"))
    monkeypatch.setattr(cm, "install_camera_tool", rec("install_camera"))
    monkeypatch.setattr(cm, "install_silence_tool", rec("install_silence"))
    monkeypatch.setattr(cm, "install_introspection_tool", rec("install_introspection"))
    monkeypatch.setattr(cm, "install_guide_tool", rec("install_guide"))
    monkeypatch.setattr(cm, "install_mcp_tools", rec("install_mcp"))
    monkeypatch.setattr(cm, "install_prompt_filter", rec("install_prompt"))

    monkeypatch.setattr(cm, "remove_transcript_tap", lambda t: order.append("remove_transcript"))
    monkeypatch.setattr(cm, "remove_inject_reader", lambda t: order.append("remove_inject"))
    monkeypatch.setattr(cm, "restore_motion_tools", lambda t: order.append("remove_strip"))
    monkeypatch.setattr(cm, "remove_sleep_tool", lambda t: order.append("remove_sleep"))
    monkeypatch.setattr(cm, "remove_agent_tool", lambda t: order.append("remove_agent"))
    monkeypatch.setattr(cm, "remove_camera_tool", lambda t: order.append("remove_camera"))
    monkeypatch.setattr(cm, "remove_silence_tool", lambda t: order.append("remove_silence"))
    monkeypatch.setattr(cm, "remove_introspection_tool", lambda t: order.append("remove_introspection"))
    monkeypatch.setattr(cm, "remove_guide_tool", lambda t: order.append("remove_guide"))
    monkeypatch.setattr(cm, "remove_mcp_tools", lambda t: order.append("remove_mcp"))
    monkeypatch.setattr(cm, "remove_prompt_filter", lambda t: order.append("remove_prompt"))

    moves, hw = _conv_doubles()

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        order.append("conv_run")

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []
    mgr.run()

    # Install: guide before mcp before prompt.
    assert order.index("install_guide") < order.index("install_mcp")
    assert order.index("install_mcp") < order.index("install_prompt")
    assert order.index("install_mcp") < order.index("conv_run")
    # Remove: mcp teardown is FIRST of everything in the finally.
    finally_removes = [x for x in order if x.startswith("remove_")]
    assert finally_removes[0] == "remove_mcp"
    # And it unwinds before the guide tool it was installed after.
    assert order.index("remove_mcp") < order.index("remove_guide")


def test_run_gives_worker_thread_an_event_loop():
    """Regression: the stock conv handler ctor calls
    ``asyncio.get_event_loop()``. On a worker thread Python 3.12 raises
    "no current event loop" unless we set one — which crashed conv before a
    single word was exchanged. run() must make a loop available."""
    import asyncio

    moves, hw = _conv_doubles()
    seen = {}

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        # Exactly what OpenaiRealtimeHandler.__init__ does (openai_realtime:105).
        seen["loop_time"] = asyncio.get_event_loop().time()

    def _target():
        mgr = ConvManager(reachy=_fake_robot())
        mgr._load_conv = lambda: (fake_conv_run, moves, hw)
        mgr._load_handler_modules = lambda: []  # M20: skip heavy vendor imports
        try:
            mgr.run()
        except BaseException as e:  # pragma: no cover - failure path
            seen["error"] = e

    t = threading.Thread(target=_target, name="conv-loop-test")
    t.start()
    t.join(timeout=5)

    assert "error" not in seen, f"conv crashed on worker thread: {seen.get('error')!r}"
    assert isinstance(seen.get("loop_time"), float)


def test_install_failure_triggers_full_teardown(monkeypatch):
    """If any install_* call raises, all already-installed handlers must still
    be removed via the single shared finally block (regression: installs were
    outside the try so a mid-sequence failure leaked every prior handler)."""
    import reachy_subconscious_expression_app.conscious.conv_manager as cm

    installed: list[str] = []
    removed: list[str] = []

    def _install(label, raises=False):
        def _fn(*a, **k):
            if raises:
                raise RuntimeError(f"{label} install failed")
            installed.append(label)
            return f"{label}-tok"
        return _fn

    def _remove(label):
        return lambda t: removed.append(label)

    monkeypatch.setattr(cm, "install_transcript_tap", _install("transcript_tap"))
    monkeypatch.setattr(cm, "install_inject_reader", _install("inject_reader"))
    monkeypatch.setattr(cm, "strip_motion_tools", _install("motion_strip"))
    monkeypatch.setattr(cm, "install_sleep_tool", _install("sleep_tool", raises=True))
    # installs after the failing one should never run
    monkeypatch.setattr(cm, "install_agent_tool", _install("agent_tool"))
    monkeypatch.setattr(cm, "install_camera_tool", _install("camera_tool"))
    monkeypatch.setattr(cm, "install_silence_tool", _install("silence_tool"))
    monkeypatch.setattr(cm, "install_introspection_tool", _install("introspection_tool"))
    monkeypatch.setattr(cm, "install_guide_tool", _install("guide_tool"))
    monkeypatch.setattr(cm, "install_mcp_tools", _install("mcp_tools"))
    monkeypatch.setattr(cm, "install_prompt_filter", _install("prompt_filter"))

    monkeypatch.setattr(cm, "remove_transcript_tap", _remove("transcript_tap"))
    monkeypatch.setattr(cm, "remove_inject_reader", _remove("inject_reader"))
    monkeypatch.setattr(cm, "restore_motion_tools", _remove("motion_strip"))
    monkeypatch.setattr(cm, "remove_sleep_tool", _remove("sleep_tool"))
    monkeypatch.setattr(cm, "remove_agent_tool", _remove("agent_tool"))
    monkeypatch.setattr(cm, "remove_camera_tool", _remove("camera_tool"))
    monkeypatch.setattr(cm, "remove_silence_tool", _remove("silence_tool"))
    monkeypatch.setattr(cm, "remove_introspection_tool", _remove("introspection_tool"))
    monkeypatch.setattr(cm, "remove_guide_tool", _remove("guide_tool"))
    monkeypatch.setattr(cm, "remove_mcp_tools", _remove("mcp_tools"))
    monkeypatch.setattr(cm, "remove_prompt_filter", _remove("prompt_filter"))

    moves, hw = _conv_doubles()
    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (lambda *a, **k: None, moves, hw)
    mgr._load_handler_modules = lambda: []

    try:
        mgr.run()
    except RuntimeError as e:
        assert "sleep_tool install failed" in str(e)

    # Only the three installs before the failing one ran
    assert installed == ["transcript_tap", "inject_reader", "motion_strip"]
    # All three that were installed must be removed in the finally
    assert "transcript_tap" in removed
    assert "inject_reader" in removed
    assert "motion_strip" in removed
