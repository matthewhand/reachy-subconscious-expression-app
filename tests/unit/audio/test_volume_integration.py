"""Integration tests for wiring the VolumeController into sleep/wake + the conv
``silence`` tool.

Three seams are covered, all with FAKES — no robot connection, no amixer, no
real thread timing dependence:

  * Guardian.sleep() starts a background fade-to-silence (on a daemon thread),
    non-blocking, cancellable.
  * A GENUINE wake (Guardian.wake() and the IDLE re-summon in _on_wake_event)
    cancels any in-flight fade and calls restore_full() BEFORE the wake greeting
    is enqueued — the user requirement "volume returns to 100 only on a
    successful wake-word, and the greeting is audible".
  * The conv ``silence`` tool calls set_percent(0) and is install/remove/
    dispatch-correct exactly like the sibling conv tools (sleep/camera).
  * Default path unchanged: nothing touches the volume until a sleep/wake fires.

The Guardian builds a real VolumeController by default, but we inject a fake one
(``volume=`` ctor arg) so these tests never shell out and the fade is observable.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_silence_tool
from reachy_subconscious_expression_app.conscious.conv_silence_tool import (
    SILENCE_TOOL_NAME,
    SilenceTool,
)
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)


# ---- fakes ---------------------------------------------------------------


class FakeVolume:
    """Records calls; never shells out. Mirrors VolumeController's surface.

    ``fade_to_silence`` blocks on an internal Event so a test can prove the
    Guardian ran it on a *background* thread (the call would otherwise wedge the
    sleep transition) and that a wake cancels it. ``restore_full`` /
    ``set_percent`` just log into ``calls`` with the current monotonic order so
    "restore happened before the greeting enqueue" is checkable.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, object]] = []
        self.fade_started = threading.Event()
        self.fade_returned = threading.Event()
        self._release = threading.Event()
        self.cancel_fn = None

    def fade_to_silence(self, cancel_fn=lambda: False, **kwargs) -> None:
        self.calls.append(("fade_to_silence", None))
        self.cancel_fn = cancel_fn
        self.fade_started.set()
        # Block until either the test releases us or the cancel flag is set
        # (the real fade polls cancel_fn before each step and returns early).
        while not self._release.is_set():
            if cancel_fn():
                break
            time.sleep(0.005)
        self.fade_returned.set()

    def release_fade(self) -> None:
        self._release.set()

    def set_percent(self, p) -> bool:
        self.calls.append(("set_percent", p))
        return True

    def restore_full(self) -> bool:
        self.calls.append(("restore_full", None))
        return True


class RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")


@pytest.fixture
def queue(tmp_path):
    return DesiresQueue(path=tmp_path / "desires.jsonl")


def _guardian(state, queue, vol):
    g = Guardian(state=StateMachine(initial=state), queue=queue,
                 conscious=RecordingHook(), volume=vol)
    # No real subconscious thread / motor owner in these tests.
    g._spawn_subconscious = lambda: None
    g._stop_subconscious = lambda: None
    return g


# ---- Part A: guardian fade on sleep --------------------------------------


def test_sleep_starts_fade_to_silence_on_background_thread(queue):
    """sleep() kicks off fade_to_silence on a daemon thread WITHOUT blocking
    the transition (the fake fade blocks until released, yet sleep() returns)."""
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)

    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING  # transition not blocked by the fade

    # The fade actually started, on a separate (daemon) thread.
    assert vol.fade_started.wait(timeout=2.0), "fade_to_silence never started"
    assert ("fade_to_silence", None) in vol.calls
    t = g._volume_fade_thread
    assert t is not None and t.daemon is True
    assert t is not threading.current_thread()

    # Cleanup: let the blocked fake fade finish so the daemon thread exits.
    vol.release_fade()


def test_sleep_fade_is_cancellable_via_event(queue):
    """The cancel_fn handed to fade_to_silence is the guardian's cancel Event's
    is_set — setting the Event makes the in-flight fade return early."""
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)
    g.sleep("test")
    assert vol.fade_started.wait(timeout=2.0)

    # Not cancelled yet.
    assert vol.cancel_fn() is False
    # Drive the documented cancel path.
    g._volume_fade_cancel.set()
    assert vol.cancel_fn() is True
    assert vol.fade_returned.wait(timeout=2.0), "fade did not honour cancel"


def test_sleep_does_not_start_second_fade_while_one_running(queue):
    """A re-sleep while a fade is still in flight does not spawn a 2nd fade."""
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)
    g.sleep("first")
    assert vol.fade_started.wait(timeout=2.0)
    first_thread = g._volume_fade_thread

    # Already SLEEPING -> sleep() short-circuits; but call the starter directly
    # to prove the "already running" guard (the SLEEPING no-op would hide it).
    g._start_volume_fade_to_silence()
    assert g._volume_fade_thread is first_thread
    assert [c for c in vol.calls if c[0] == "fade_to_silence"] == [("fade_to_silence", None)]
    vol.release_fade()


def test_sleep_survives_volume_failure(queue):
    """A volume/amixer hiccup must NEVER break the sleep transition.

    The real fade_to_silence/set_percent SWALLOW amixer errors and return
    normally (volume.py logs + continues), so the realistic failure mode is "the
    fade ran but did nothing", not "the fade raised". sleep() must transition
    either way.
    """
    class DudVolume(FakeVolume):
        def fade_to_silence(self, cancel_fn=lambda: False, **kwargs):
            # amixer absent on this host: log+continue, return without effect.
            self.calls.append(("fade_to_silence", None))
            self.fade_returned.set()

    vol = DudVolume()
    g = _guardian(State.IDLE, queue, vol)
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert ("fade_to_silence", None) in vol.calls


def test_start_fade_swallows_thread_spawn_failure(queue, monkeypatch):
    """Even if thread spawn itself raises, sleep() is unaffected (best-effort)."""
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)

    def boom(*a, **k):
        raise RuntimeError("no threads")

    monkeypatch.setattr(threading, "Thread", boom)
    # Should not raise.
    g._start_volume_fade_to_silence()
    assert ("fade_to_silence", None) not in vol.calls


# ---- Part A: restore on a genuine wake -----------------------------------


def test_wake_cancels_fade_and_restores_before_greeting(queue):
    """wake() sets the cancel Event (stopping any in-flight fade) and calls
    restore_full() BEFORE the greeting desire is enqueued."""
    vol = FakeVolume()
    g = _guardian(State.SLEEPING, queue, vol)

    order: list[str] = []
    # Tap the greet enqueue so we can assert restore precedes it.
    orig_greet = g._enqueue_greet_desire
    def _tap_greet(*a, **k):
        order.append("greet")
        return orig_greet(*a, **k)
    g._enqueue_greet_desire = _tap_greet
    # restore_full records into the same order list.
    orig_restore = vol.restore_full
    def _tap_restore():
        order.append("restore_full")
        return orig_restore()
    vol.restore_full = _tap_restore

    assert g.wake("mic") is True
    assert g.state.current == State.LISTENING
    # restore_full happened, and strictly before the greeting enqueue.
    assert "restore_full" in order
    assert "greet" in order
    assert order.index("restore_full") < order.index("greet")
    # The cancel Event was set (so any live fade stops diving).
    assert g._volume_fade_cancel.is_set()


def test_full_sleep_then_wake_restores_volume(queue):
    """End-to-end on one Guardian: sleep starts the fade, wake cancels it +
    restores, and the fade thread (a daemon) exits because cancel fired."""
    vol = FakeVolume()
    g = _guardian(State.SLEEPING, queue, vol)

    # Go to sleep first (from a fresh awake state) so a real fade is in flight.
    g.state = StateMachine(initial=State.IDLE)
    g.sleep("test")
    assert vol.fade_started.wait(timeout=2.0)
    assert not vol.fade_returned.is_set()  # still fading

    # Now a genuine wake.
    assert g.wake("mic") is True
    # restore_full was called and the in-flight fade returned (cancelled).
    assert ("restore_full", None) in vol.calls
    assert vol.fade_returned.wait(timeout=2.0), "fade not cancelled by wake"


def test_idle_resummon_restores_volume_before_regreet(queue, tmp_path, monkeypatch):
    """A wake-word while already IDLE (e.g. after the silence tool muted) also
    restores volume before the re-greet — the 'returns on next wake-word'
    contract the silence tool advertises."""
    activity_file = tmp_path / "activity.ts"
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.ACTIVITY_FILE",
        activity_file,
    )
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)
    g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current == State.IDLE  # no transition
    assert ("restore_full", None) in vol.calls


def test_wake_survives_volume_failure(queue):
    """A restore/amixer hiccup must NEVER break the wake transition."""
    class BoomVolume(FakeVolume):
        def restore_full(self):
            raise RuntimeError("amixer gone")

    vol = BoomVolume()
    g = _guardian(State.SLEEPING, queue, vol)
    assert g.wake("mic") is True
    assert g.state.current == State.LISTENING
    # Greeting still enqueued despite the volume failure.
    drained = queue.drain()
    assert any(d.intent == "greet" for d in drained)


# ---- default path unchanged ----------------------------------------------


def test_default_path_does_not_touch_volume(queue):
    """No sleep/wake fired → the volume controller is never called."""
    vol = FakeVolume()
    g = _guardian(State.IDLE, queue, vol)
    # Constructing + sitting idle touches nothing.
    assert vol.calls == []
    # An ignored wake (not SLEEPING/IDLE -> mid-interaction) also leaves it alone.
    g.state = StateMachine(initial=State.SPEAKING)
    g._on_wake_event("okay_nabu", 0.9)
    assert vol.calls == []


@pytest.mark.real_volume
def test_guardian_builds_default_volume_controller(queue):
    """When no volume is injected the Guardian builds a real VolumeController
    (it does not shell out until a method is called)."""
    from reachy_subconscious_expression_app.audio.volume import VolumeController
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue,
                 conscious=RecordingHook())
    assert isinstance(g._volume, VolumeController)


# ---- Part B: the conv silence tool ---------------------------------------


@pytest.fixture
def fake_core(monkeypatch):
    """Install a fake reachy_mini_conversation_app.tools.core_tools module."""
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "do_nothing": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "do_nothing"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


def test_silence_tool_calls_set_percent_zero_and_confirms_muted():
    vol = FakeVolume()
    tool = SilenceTool(vol)
    out = asyncio.run(tool(None, reason="user asked me to hush"))
    assert out == {"ok": True, "muted": True}
    assert ("set_percent", 0) in vol.calls


def test_silence_tool_never_raises_on_volume_failure():
    class BoomVolume(FakeVolume):
        def set_percent(self, p):
            raise RuntimeError("amixer gone")

    tool = SilenceTool(BoomVolume())
    # Must not raise; still confirms muted so the model acknowledges.
    out = asyncio.run(tool(None))
    assert out == {"ok": True, "muted": True}


def test_silence_tool_spec_shape():
    spec = SilenceTool(FakeVolume()).spec()
    assert spec["type"] == "function"
    assert spec["name"] == SILENCE_TOOL_NAME
    assert spec["parameters"]["type"] == "object"


def test_install_adds_silence_tool_to_both_globals(fake_core):
    vol = FakeVolume()
    token = conv_silence_tool.install_silence_tool(vol)
    assert token is not None
    assert SILENCE_TOOL_NAME in fake_core.ALL_TOOLS
    assert SILENCE_TOOL_NAME in {s["name"] for s in fake_core.ALL_TOOL_SPECS}
    # pre-existing tools untouched
    assert "camera" in fake_core.ALL_TOOLS
    assert "do_nothing" in fake_core.ALL_TOOLS


def test_remove_restores_both_globals(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = conv_silence_tool.install_silence_tool(FakeVolume())
    conv_silence_tool.remove_silence_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_does_not_duplicate_spec_on_double_install(fake_core):
    t1 = conv_silence_tool.install_silence_tool(FakeVolume())
    conv_silence_tool.install_silence_tool(FakeVolume())  # second over first
    names = [s["name"] for s in fake_core.ALL_TOOL_SPECS]
    assert names.count(SILENCE_TOOL_NAME) == 1
    conv_silence_tool.remove_silence_tool(t1)
    assert SILENCE_TOOL_NAME not in fake_core.ALL_TOOLS


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert conv_silence_tool.install_silence_tool(FakeVolume()) is None


def test_remove_is_safe_with_none():
    conv_silence_tool.remove_silence_tool(None)  # must not raise


def test_installed_silence_tool_is_dispatchable(fake_core):
    """The instance placed in ALL_TOOLS mutes via the shared controller."""
    vol = FakeVolume()
    conv_silence_tool.install_silence_tool(vol)
    looked_up = fake_core.ALL_TOOLS[SILENCE_TOOL_NAME]
    out = asyncio.run(looked_up(None, reason="quiet please"))
    assert out == {"ok": True, "muted": True}
    assert ("set_percent", 0) in vol.calls


# ---- Part B: ConvManager wiring (LIFO install/remove) --------------------


def test_conv_manager_installs_and_removes_silence_tool(monkeypatch):
    """ConvManager.run() installs the silence tool and removes it on teardown,
    passing a shared VolumeController. We stub the conv run so no real conv app
    is needed and capture install/remove ordering."""
    from reachy_subconscious_expression_app.conscious import conv_manager as cm

    events: list[str] = []
    seen = {}

    def fake_install(vol, *a, **k):
        events.append("install_silence")
        seen["vol"] = vol
        return ("tok",)

    def fake_remove(token):
        events.append("remove_silence")

    monkeypatch.setattr(cm, "install_silence_tool", fake_install)
    monkeypatch.setattr(cm, "remove_silence_tool", fake_remove)
    # Neutralise the other conv seams so run() is a thin shell around conv_run.
    for name in ("install_transcript_tap", "strip_motion_tools", "install_sleep_tool",
                 "install_agent_tool", "install_camera_tool", "install_prompt_filter"):
        monkeypatch.setattr(cm, name, lambda *a, **k: None)
    for name in ("remove_transcript_tap", "restore_motion_tools", "remove_sleep_tool",
                 "remove_agent_tool", "remove_camera_tool", "remove_prompt_filter"):
        monkeypatch.setattr(cm, name, lambda *a, **k: None)

    moves = types.SimpleNamespace(MovementManager=object)
    hw = types.SimpleNamespace(HeadWobbler=object)

    def fake_conv_run(args, robot=None, app_stop_event=None, **k):
        events.append("conv_run")

    from unittest.mock import MagicMock
    robot = MagicMock()
    robot.client = MagicMock()
    robot.media = MagicMock()
    mgr = cm.ConvManager(reachy=robot)
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr.run()

    # Installed before conv ran, removed after (LIFO unwind in finally).
    assert events == ["install_silence", "conv_run", "remove_silence"]
    # A real VolumeController was passed to the tool.
    from reachy_subconscious_expression_app.audio.volume import VolumeController
    assert isinstance(seen["vol"], VolumeController)
