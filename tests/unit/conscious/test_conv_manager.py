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
    monkeypatch.setattr(cm, "install_nonblocking_mic", _install("mic_pump"))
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
    monkeypatch.setattr(cm, "remove_nonblocking_mic", _remove("mic_pump"))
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

    # Only the installs before the failing one ran
    assert installed == ["transcript_tap", "mic_pump", "inject_reader", "motion_strip"]
    # Every one that was installed must be removed in the finally
    assert "transcript_tap" in removed
    assert "mic_pump" in removed
    assert "inject_reader" in removed
    assert "motion_strip" in removed


def test_conv_run_sanitizes_all_openai_env_forces_hf_and_token(monkeypatch):
    """Drive real ConvManager.run() entry (via _load seam) with polluting
    OPENAI_* + BACKEND + HF_TOKEN setup. Assert sanitization removes all
    OPENAI_*, forces BACKEND_PROVIDER=huggingface, HF_TOKEN present from
    the provided, and that HF handler class is forced on the stock module
    at the conv_run call site. Run twice for consistency. Also verify
    restore puts env back.
    """
    import os

    # Start clean for the keys we care about (monkeypatch will restore)
    for k in list(os.environ):
        if k.startswith("OPENAI_") or k in ("BACKEND_PROVIDER", "HF_TOKEN", "CONVERSATION_BACKEND"):
            monkeypatch.delenv(k, raising=False)

    # Simulate the grief scenario: service .env / process has OPENAI keys + wrong backend
    monkeypatch.setenv("OPENAI_API_KEY", "sk-pollute-service-123456")
    monkeypatch.setenv("OPENAI_ORGANIZATION", "org-pollute")
    monkeypatch.setenv("OPENAI_FOO_EXTRA", "extra")
    monkeypatch.setenv("BACKEND_PROVIDER", "openai")
    monkeypatch.setenv("HF_TOKEN", "hf-unit-test-token-from-env-xyz")
    # CONVERSATION_BACKEND left out or default to show we force via BACKEND

    # capture pre values to re-apply after run for restore assert (prepare early
    # cleans; dotenv not re-polluting in seam, so post-run may be clean state)
    pre_polluted = {k: os.environ.get(k) for k in list(os.environ) if (k.startswith("OPENAI_") or k in ("BACKEND_PROVIDER", "CONVERSATION_BACKEND")) and os.environ.get(k)}

    runs = []

    def _make_fake(captured):
        def fake_conv_run(args, robot=None, app_stop_event=None, **kwargs):
            openai_present = [k for k in os.environ if k.startswith("OPENAI_")]
            captured["openai_at_call"] = openai_present
            captured["backend_at_call"] = os.environ.get("BACKEND_PROVIDER")
            captured["conv_backend_at_call"] = os.environ.get("CONVERSATION_BACKEND")
            captured["hf_present_at_call"] = bool(os.environ.get("HF_TOKEN"))
            captured["hf_value_at_call"] = os.environ.get("HF_TOKEN")
            # Verify HF force took effect (class replacement before the stock import inside run)
            try:
                import reachy_mini_conversation_app.openai_realtime as stock_oa_mod
                from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler as _HFCls
                captured["handler_forced_is_hf"] = (getattr(stock_oa_mod, "OpenaiRealtimeHandler", None) is _HFCls)
            except Exception as e:
                captured["handler_forced_is_hf"] = False
                captured["handler_force_err"] = repr(e)
            captured["args_headless"] = getattr(args, "no_camera", None)
            runs.append(dict(captured))  # record
        return fake_conv_run

    moves, hw = _conv_doubles()

    # Use monkeypatch for fake reachy_mini_* submodules (pytest auto-restores
    # original sys.modules state after test, preventing pollution of later
    # tests like test_desire_tools that do `from reachy_mini...core_tools import Tool`).
    # This allows the late HF force (the from our hf + assign) to succeed in
    # harnesses without the stock on default sys.path, while still driving
    # real ConvManager.run + sanitize.
    import sys
    import types as _types
    def _mkmod(name):
        m = _types.ModuleType(name)
        if name == "reachy_mini_conversation_app":
            m.__path__ = []
        return m

    # originals remembered by monkeypatch
    for full, short in [
        ("reachy_mini_conversation_app", "rm_pkg"),
        ("reachy_mini_conversation_app.config", "cfg"),
        ("reachy_mini_conversation_app.prompts", "pr"),
        ("reachy_mini_conversation_app.base_realtime", "br"),
        ("reachy_mini_conversation_app.tools.core_tools", "tc"),
        ("reachy_mini_conversation_app.openai_realtime", "oa"),
    ]:
        monkeypatch.setitem(sys.modules, full, _mkmod(full))

    # populate the fakes with minimal attrs needed by hf_realtime + force + sanitize path
    sys.modules["reachy_mini_conversation_app"].config = sys.modules["reachy_mini_conversation_app.config"]
    sys.modules["reachy_mini_conversation_app.config"].HF_BACKEND = "huggingface"
    sys.modules["reachy_mini_conversation_app.config"].HF_LOCAL_CONNECTION_MODE = "deployed"
    sys.modules["reachy_mini_conversation_app.config"].config = _types.SimpleNamespace()
    sys.modules["reachy_mini_conversation_app.config"].get_hf_direct_ws_url = lambda: None
    def _p(u): return _types.SimpleNamespace(base_url="", websocket_base_url="", connect_query={}, has_realtime_path=True)
    sys.modules["reachy_mini_conversation_app.config"].parse_hf_realtime_url = _p
    sys.modules["reachy_mini_conversation_app.config"].get_hf_connection_selection = lambda: _types.SimpleNamespace(mode="deployed", session_url=None)

    sys.modules["reachy_mini_conversation_app.prompts"].get_session_voice = lambda d=None: "cedar"
    sys.modules["reachy_mini_conversation_app.prompts"].get_session_instructions = lambda: "instructions"

    sys.modules["reachy_mini_conversation_app.base_realtime"].BaseRealtimeHandler = object
    sys.modules["reachy_mini_conversation_app.base_realtime"].InputTranscriptChunksByItem = _types.SimpleNamespace
    sys.modules["reachy_mini_conversation_app.base_realtime"].to_realtime_tools_config = lambda s: []

    sys.modules["reachy_mini_conversation_app.tools.core_tools"].get_active_tool_specs = lambda d: []

    sys.modules["reachy_mini_conversation_app.openai_realtime"].OpenaiRealtimeHandler = object

    # Real M80 seam will execute in this test (AC3); no prompt stub to avoid pollution.
    # Hermetic in test_conv_prompt.py keeps prompt tests independent.

    # To drive more of the *real* transplanted stock (per skeptic on seam-only),
    # if stock package importable (verif runs use PYTHONPATH), use the real
    # _load_conv (executes real `import reachy_mini_conversation_app.main ...` etc).
    # We wrap only the run func returned to capture at boundary (no full stock
    # body exec). This hits real stock module load/selection + our sanitize/force.
    try:
        import reachy_mini_conversation_app.main as _probe  # noqa: F401
        use_real_load = True
    except Exception:
        use_real_load = False

    # First invocation
    cap1 = {}
    mgr1 = ConvManager(reachy=_fake_robot())
    if use_real_load:
        # ensure minimal for stock tools code paths that the snapshot may miss
        try:
            import reachy_mini_conversation_app.tools.core_tools as _core
            if not hasattr(_core, 'ALL_TOOLS'):
                _core.ALL_TOOLS = {}
        except Exception:
            pass
        real_load = mgr1._load_conv
        def _make_real_seam():
            real_conv_run, real_moves, real_hw = real_load()
            def _seam(args, robot=None, app_stop_event=None, **k):
                openai_present = [kk for kk in os.environ if kk.startswith("OPENAI_")]
                cap1["openai_at_call"] = openai_present
                cap1["backend_at_call"] = os.environ.get("BACKEND_PROVIDER")
                cap1["conv_backend_at_call"] = os.environ.get("CONVERSATION_BACKEND")
                cap1["hf_present_at_call"] = bool(os.environ.get("HF_TOKEN"))
                cap1["hf_value_at_call"] = os.environ.get("HF_TOKEN")
                cap1["args_headless"] = getattr(args, "no_camera", None)
                try:
                    import reachy_mini_conversation_app.openai_realtime as soa_mod
                    from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler as HFCls
                    cap1["handler_forced_is_hf"] = getattr(soa_mod, "OpenaiRealtimeHandler", None) is HFCls
                except Exception as e:
                    cap1["handler_forced_is_hf"] = False
                    cap1["handler_force_err"] = repr(e)
                runs.append(dict(cap1))
                # Actually drive the real transplanted conv_run body/selection
                # (this executes the stock code path under the prepared env).
                try:
                    real_conv_run(args, robot=robot, app_stop_event=app_stop_event, **k)
                except Exception as e:
                    # partial stock snapshot may lack some symbols; the execution
                    # of the body (including its handler import/selection) is what matters.
                    cap1["real_body_ran_with_exc"] = True
            return _seam, real_moves, real_hw
        mgr1._load_conv = _make_real_seam
    else:
        mgr1._load_conv = lambda: (_make_fake(cap1), moves, hw)
    mgr1._load_handler_modules = lambda: []
    mgr1.run()

    assert cap1.get("args_headless") is True
    assert cap1["openai_at_call"] == [], f"OPENAI_* leaked into conv_run: {cap1['openai_at_call']}"
    assert cap1["backend_at_call"] == "huggingface", f"backend not forced: {cap1['backend_at_call']}"
    assert cap1.get("conv_backend_at_call") == "huggingface"
    assert cap1["hf_present_at_call"] is True
    assert "hf-unit-test-token-from-env-xyz" in (cap1.get("hf_value_at_call") or "")
    assert cap1["handler_forced_is_hf"] is True, "HFRealtimeHandler was not forced at call site"

    # Rely on real finally restore (prepare snapshot captured before stock).
    # (pre_polluted hack removed; if restore is working the values are back.)
    assert os.environ.get("OPENAI_API_KEY") == "sk-pollute-service-123456"
    assert os.environ.get("BACKEND_PROVIDER") == "openai"

    # Second invocation (fresh mgr, re-pollute to simulate, prove consistent)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-pollute-service-123456")
    monkeypatch.setenv("BACKEND_PROVIDER", "openai")
    monkeypatch.setenv("HF_TOKEN", "hf-unit-test-token-from-env-xyz")

    cap2 = {}
    mgr2 = ConvManager(reachy=_fake_robot())
    if use_real_load:
        try:
            import reachy_mini_conversation_app.tools.core_tools as _core
            if not hasattr(_core, 'ALL_TOOLS'):
                _core.ALL_TOOLS = {}
        except Exception:
            pass
        real_load2 = mgr2._load_conv
        def _make_real_seam2():
            real_cr, rm, rh = real_load2()
            def _seam2(args, **k):
                cap2["openai_at_call"] = [kk for kk in os.environ if kk.startswith("OPENAI_")]
                cap2["backend_at_call"] = os.environ.get("BACKEND_PROVIDER")
                cap2["conv_backend_at_call"] = os.environ.get("CONVERSATION_BACKEND")
                cap2["hf_present_at_call"] = bool(os.environ.get("HF_TOKEN"))
                try:
                    import reachy_mini_conversation_app.openai_realtime as soa2
                    from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler as H2
                    cap2["handler_forced_is_hf"] = getattr(soa2, "OpenaiRealtimeHandler", None) is H2
                except Exception:
                    cap2["handler_forced_is_hf"] = False
                try:
                    real_cr(args, **k)
                except Exception:
                    cap2["real_body_ran_with_exc"] = True
            return _seam2, rm, rh
        mgr2._load_conv = _make_real_seam2
    else:
        mgr2._load_conv = lambda: (_make_fake(cap2), moves, hw)
    mgr2._load_handler_modules = lambda: []
    mgr2.run()

    assert cap2["openai_at_call"] == []
    assert cap2["backend_at_call"] == "huggingface"
    assert cap2.get("conv_backend_at_call") == "huggingface"
    assert cap2["hf_present_at_call"] is True
    assert cap2["handler_forced_is_hf"] is True

    # Rely on real finally restore for second.
    assert os.environ.get("OPENAI_API_KEY") == "sk-pollute-service-123456"
    assert os.environ.get("BACKEND_PROVIDER") == "openai"

    # sanity: two runs recorded
    assert len(runs) == 2


def test_prepare_hf_conv_environment_unsets_openai_and_forces_hf(monkeypatch):
    """Narrow direct test for the extracted prepare (AC1/AC2).

    Calls ONLY prepare_hf_conv_environment (no ConvManager, no run, no seam
    installs). Sets polluting OPENAI_* + wrong BACKEND + HF_TOKEN, asserts
    all OPENAI_* removed, BACKEND/CONVERSATION_BACKEND=huggingface, HF_TOKEN
    present, and our HF handler bound on a faked stock openai_realtime module.
    Invoked twice for consistency. This drives the shipped prepare logic in
    isolation.
    """
    import os
    # fresh env for this test
    for k in list(os.environ):
        if k.startswith("OPENAI_") or k in ("BACKEND_PROVIDER", "HF_TOKEN", "CONVERSATION_BACKEND"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-pollute-prepare-1")
    monkeypatch.setenv("OPENAI_ORG", "org1")
    monkeypatch.setenv("BACKEND_PROVIDER", "openai")
    monkeypatch.setenv("CONVERSATION_BACKEND", "openai")
    monkeypatch.setenv("HF_TOKEN", "hf-prepare-from-env-123")

    # full enough fakes so prepare's force import of our hf (which pulls reachy_mini.*)
    # succeeds and binds the class.
    import sys
    import types
    stock_pkg = types.ModuleType("reachy_mini_conversation_app")
    stock_pkg.__path__ = []
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", stock_pkg)

    cfg = types.ModuleType("reachy_mini_conversation_app.config")
    cfg.HF_BACKEND = "huggingface"
    cfg.HF_LOCAL_CONNECTION_MODE = "deployed"
    cfg.config = types.SimpleNamespace()
    cfg.get_hf_direct_ws_url = lambda: None
    def _p(u): return types.SimpleNamespace(base_url="", websocket_base_url="", connect_query={}, has_realtime_path=True)
    cfg.parse_hf_realtime_url = _p
    cfg.get_hf_connection_selection = lambda: types.SimpleNamespace(mode="deployed", session_url=None)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.config", cfg)

    pr = types.ModuleType("reachy_mini_conversation_app.prompts")
    pr.get_session_voice = lambda d=None: "x"
    pr.get_session_instructions = lambda: "i"
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", pr)

    br = types.ModuleType("reachy_mini_conversation_app.base_realtime")
    br.BaseRealtimeHandler = object
    br.InputTranscriptChunksByItem = object
    br.to_realtime_tools_config = lambda s: []
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.base_realtime", br)

    tc = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    tc.get_active_tool_specs = lambda d: []
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools.core_tools", tc)

    stock_oa = types.ModuleType("reachy_mini_conversation_app.openai_realtime")
    stock_oa.OpenaiRealtimeHandler = object()  # placeholder to be overwritten
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.openai_realtime", stock_oa)

    from reachy_subconscious_expression_app.conscious.conv_manager import prepare_hf_conv_environment
    from reachy_subconscious_expression_app.conversation.huggingface_realtime import HuggingFaceRealtimeHandler as _HF

    snap1 = prepare_hf_conv_environment()
    openai_left1 = [k for k in os.environ if k.startswith("OPENAI_")]
    assert len(openai_left1) == 0, f"OPENAI leaked: {openai_left1}"
    assert os.environ.get("BACKEND_PROVIDER") == "huggingface"
    assert os.environ.get("CONVERSATION_BACKEND") == "huggingface"
    assert os.environ.get("HF_TOKEN")  # present
    # handler must be our class (prepare bound it)
    bound = getattr(stock_oa, "OpenaiRealtimeHandler", None)
    assert bound is _HF, f"handler not forced to HF, got {bound}"

    # second call, re-pollute first
    monkeypatch.setenv("OPENAI_API_KEY", "sk-pollute-prepare-2")
    monkeypatch.setenv("BACKEND_PROVIDER", "gemini")
    snap2 = prepare_hf_conv_environment()
    openai_left2 = [k for k in os.environ if k.startswith("OPENAI_")]
    assert len(openai_left2) == 0
    assert os.environ.get("BACKEND_PROVIDER") == "huggingface"
    assert os.environ.get("CONVERSATION_BACKEND") == "huggingface"
    assert getattr(stock_oa, "OpenaiRealtimeHandler", None)  # still bound our

    # snapshots returned (basic shape)
    assert isinstance(snap1, dict) and isinstance(snap2, dict)


def test_managed_hf_conv_session_restores_on_setup_failure(monkeypatch):
    """Prove AC3: env is restored even on setup failure after prepare.

    Monkeypatch _load_conv (or proxy setup) to raise after polluting env.
    Drive via minimal seam. Assert every OPENAI_* is restored.
    """
    import os
    for k in list(os.environ):
        if k.startswith("OPENAI_") or k in ("BACKEND_PROVIDER", "CONVERSATION_BACKEND"):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-restore-fail-1")
    monkeypatch.setenv("OPENAI_ORG", "org-fail")
    monkeypatch.setenv("BACKEND_PROVIDER", "openai")

    # minimal fakes
    import sys
    import types as _t
    for n in ["reachy_mini_conversation_app", "reachy_mini_conversation_app.config", "reachy_mini_conversation_app.prompts", "reachy_mini_conversation_app.base_realtime", "reachy_mini_conversation_app.tools.core_tools", "reachy_mini_conversation_app.openai_realtime"]:
        m = _t.ModuleType(n)
        if n == "reachy_mini_conversation_app":
            m.__path__ = []
        monkeypatch.setitem(sys.modules, n, m)
    sys.modules["reachy_mini_conversation_app.config"].HF_BACKEND = "huggingface"
    sys.modules["reachy_mini_conversation_app.config"].config = _t.SimpleNamespace()
    sys.modules["reachy_mini_conversation_app.openai_realtime"].OpenaiRealtimeHandler = object()

    from reachy_subconscious_expression_app.conscious.conv_manager import ConvManager, managed_hf_conv_session

    # Raise from *inside the _load_conv call itself* (not the returned run func)
    # so we hit the guarded load-except path that does explicit _restore before raise.
    # (Previously the lambda returned a boom func that was called later in seams try.)
    def _load_that_raises():
        raise RuntimeError("simulated _load_conv failure after prepare (pre-seams)")

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = _load_that_raises
    mgr._load_handler_modules = lambda: []

    try:
        mgr.run()
    except RuntimeError:
        pass

    # env must be restored (via load guard + managed context finally)
    assert os.environ.get("OPENAI_API_KEY") == "sk-restore-fail-1"
    assert os.environ.get("BACKEND_PROVIDER") == "openai"


def test_run_installs_and_removes_saas_upgrade_tool(monkeypatch):
    """Issue #11 — provider_mode is installed for the folded session and
    removed in the same finally as desk_ping."""
    import reachy_subconscious_expression_app.conscious.conv_manager as cm

    calls = []

    monkeypatch.setattr(
        cm, "install_saas_upgrade_tool",
        lambda: calls.append("install") or "saas-tok",
    )
    monkeypatch.setattr(
        cm, "remove_saas_upgrade_tool",
        lambda t: calls.append(("remove", t)),
    )

    moves, hw = _conv_doubles()

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        calls.append("conv_run")

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []
    mgr.run()

    assert calls[0] == "install"
    assert "conv_run" in calls
    assert calls[-1] == ("remove", "saas-tok")
    assert calls.index("install") < calls.index("conv_run")
    assert calls.index("conv_run") < calls.index(("remove", "saas-tok"))


def test_run_installs_and_removes_audio_tool_and_disables_sfx(monkeypatch):
    """Issue #16 — audio_control is installed during _run_conv() and removed in finally,
    and SFX is disabled during chat mode and restored afterwards."""
    import reachy_subconscious_expression_app.conscious.conv_manager as cm
    from reachy_subconscious_expression_app.expression import animation_audio

    calls = []

    monkeypatch.setattr(
        cm, "install_audio_tool",
        lambda: calls.append("install_audio") or "audio-tok-123",
    )
    monkeypatch.setattr(
        cm, "remove_audio_tool",
        lambda t: calls.append(("remove_audio", t)),
    )

    sfx_calls = []
    monkeypatch.setattr(animation_audio, "sound_enabled", lambda: True)
    monkeypatch.setattr(
        animation_audio, "set_sound_enabled",
        lambda on, **kw: sfx_calls.append((on, kw.get("mute_volume"))),
    )

    moves, hw = _conv_doubles()

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        calls.append("conv_run")

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []
    mgr._run_conv()

    assert "install_audio" in calls
    assert "conv_run" in calls
    assert ("remove_audio", "audio-tok-123") in calls
    assert calls.index("install_audio") < calls.index("conv_run")
    assert calls.index("conv_run") < calls.index(("remove_audio", "audio-tok-123"))

    # Verify SFX was disabled (mute_volume=False) before conv and restored after
    assert sfx_calls == [(False, False), (True, False)]


def test_run_swaps_in_nonblocking_mic_record_loop_for_the_session():
    """The stock record loop blocks the conv asyncio loop on the GStreamer
    mic pull, starving aiortc's UDP socket until the Pipecat server's ICE
    consent checks time out (~32 s drop). run() must swap in the threaded
    reader for the session and put the original back afterwards."""
    from reachy_subconscious_expression_app.conscious import conv_mic_pump

    async def stock_record_loop(self):  # pragma: no cover - identity only
        return None

    console = types.SimpleNamespace(
        LocalStream=type("LocalStream", (), {"record_loop": stock_record_loop}))
    moves, hw = _conv_doubles()
    seen = {}

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        seen["record_loop"] = console.LocalStream.record_loop

    mgr = ConvManager(reachy=_fake_robot())
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: []
    mgr._load_console = lambda: console
    mgr.run()

    assert seen["record_loop"] is conv_mic_pump.nonblocking_record_loop
    assert console.LocalStream.record_loop is stock_record_loop


def test_conv_media_push_counts_written_reply_audio(monkeypatch):
    """play_loop's push_audio_sample through the shared proxy is the speaker
    hop the per-reply meter reports as ``written``."""
    import numpy as np
    from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

    meter = ram.ReplyAudioMeter(gap_s=0.6)
    monkeypatch.setattr(ram, "METER", meter)
    robot = MagicMock()
    robot.media.get_output_audio_samplerate.return_value = 16000
    proxy = _SharedRobotProxy(robot)
    meter.received(960, 48000, now=1.0)
    frame = np.zeros((320, 2), dtype=np.float32)
    proxy.media.push_audio_sample(frame)
    robot.media.push_audio_sample.assert_called_once_with(frame)
    assert meter._wr.frames == 1
    assert abs(meter._wr.seconds - 0.02) < 1e-9


def test_written_reply_audio_counts_time_samples_for_any_frame_layout(monkeypatch):
    import numpy as np
    from reachy_subconscious_expression_app.conversation import reply_audio_meter as ram

    meter = ram.ReplyAudioMeter(gap_s=0.6)
    monkeypatch.setattr(ram, "METER", meter)
    robot = MagicMock()
    robot.media.get_output_audio_samplerate.return_value = 16000
    proxy = _SharedRobotProxy(robot)
    meter.received(960, 48000, now=1.0)
    for frame in (np.zeros(320, np.float32), np.zeros((320, 2), np.float32),
                  np.zeros((1, 320), np.float32)):
        proxy.media.push_audio_sample(frame)
    assert meter._wr.frames == 3
    assert abs(meter._wr.seconds - 0.06) < 1e-9
