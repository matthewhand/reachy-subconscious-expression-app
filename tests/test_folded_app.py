"""M62 — FoldedApp shell + guardian shared-handle threading."""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock

import reachy_subconscious_expression_app.folded_app as folded_app
import reachy_subconscious_expression_app.guardian.orchestrator as orch
from reachy_subconscious_expression_app.conscious.hook import InProcessConsciousHook
from reachy_subconscious_expression_app.motor_lock import MotorLockHeld
from reachy_subconscious_expression_app.tts.audio_sink import MediaAudioSink


# ---- guardian threads the shared handle into the subconscious -------------

def test_guardian_injects_reachy_into_subconscious(monkeypatch):
    seen = {}

    class _RecordingService:
        # **kwargs so the fake tolerates the guardian's evolving injection
        # contract (M86.1 suppress_ambient_fn, M86.2 motor_paused_fn, …) without
        # this test needing an edit each time a new gate predicate is added.
        def __init__(self, *, queue=None, state_machine=None, reachy=None, **kwargs):
            seen["reachy"] = reachy

        def run(self):  # thread target — return immediately
            return 0

    monkeypatch.setattr(orch, "SubconsciousService", _RecordingService)
    sentinel = object()
    g = orch.Guardian(reachy=sentinel)
    g._spawn_subconscious()
    assert seen["reachy"] is sentinel


def test_guardian_without_reachy_self_owns(monkeypatch):
    seen = {}

    class _RecordingService:
        # **kwargs: see the note in the sibling test above.
        def __init__(self, *, queue=None, state_machine=None, reachy=None, **kwargs):
            seen["reachy"] = reachy

        def run(self):
            return 0

    monkeypatch.setattr(orch, "SubconsciousService", _RecordingService)
    g = orch.Guardian()  # no reachy
    g._spawn_subconscious()
    assert seen["reachy"] is None


# ---- FoldedApp wiring ------------------------------------------------------

class _FakeReachy:
    def __init__(self):
        self.media = MagicMock()
        self.client = MagicMock()


class _FakeReachyMini:
    def __init__(self, *a, **k):
        self.robot = _FakeReachy()

    def __enter__(self):
        return self.robot

    def __exit__(self, *a):
        return False


def _patch_common(monkeypatch):
    import reachy_mini
    fake_cls = _FakeReachyMini
    monkeypatch.setattr(reachy_mini, "ReachyMini", fake_cls)
    monkeypatch.setattr(folded_app, "wait_for_daemon", lambda ev: True)
    monkeypatch.setattr(folded_app, "motor_lock",
                        lambda name=None: contextlib.nullcontext())
    sinks = []
    resets = []
    monkeypatch.setattr(folded_app, "set_sink", lambda s: sinks.append(s))
    monkeypatch.setattr(folded_app, "reset_sink", lambda: resets.append(1))
    return sinks, resets


class _FakeGuardian:
    last: "_FakeGuardian | None" = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.ran = False
        _FakeGuardian.last = self

    def run(self):
        self.ran = True
        return 0

    def stop(self):
        pass


def test_run_wires_guardian_with_shared_handle_and_media_sink(monkeypatch):
    sinks, resets = _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)

    app = folded_app.FoldedApp()
    rc = app.run()

    assert rc == 0
    g = _FakeGuardian.last
    assert g is not None and g.ran is True
    # Guardian got the shared reachy + our queue + the in-process hook.
    reachy = g.kwargs["reachy"]
    assert isinstance(reachy, _FakeReachy)
    assert g.kwargs["queue"] is app.queue
    assert isinstance(g.kwargs["conscious"], InProcessConsciousHook)
    # MediaAudioSink registered against the same shared handle.
    assert len(sinks) == 1 and isinstance(sinks[0], MediaAudioSink)
    assert sinks[0]._reachy is reachy
    # Sink reset in the finally so a later run starts clean.
    assert resets == [1]


def test_run_returns_0_if_stopped_before_connect(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)
    _FakeGuardian.last = None
    app = folded_app.FoldedApp()
    app.stop()
    assert app.run() == 0
    # Never built a guardian — never connected.
    assert _FakeGuardian.last is None


def test_run_returns_3_on_motor_lock_held(monkeypatch):
    _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)

    def _raise(name=None):
        raise MotorLockHeld("held by someone else")

    monkeypatch.setattr(folded_app, "motor_lock", _raise)
    app = folded_app.FoldedApp()
    assert app.run() == 3
