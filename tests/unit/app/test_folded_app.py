"""M62 — FoldedApp shell + guardian shared-handle threading."""

from __future__ import annotations

import contextlib
from unittest.mock import MagicMock

import pytest

import reachy_subconscious_expression_app.folded_app as folded_app
import reachy_subconscious_expression_app.guardian.orchestrator as orch
from reachy_subconscious_expression_app.conscious.hook import InProcessConsciousHook
from reachy_subconscious_expression_app.core.motor_lock import MotorLockHeld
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


def test_serve_stops_guardian_when_run_raises(monkeypatch):
    """If Guardian.run() raises mid-startup (after the subconscious spawned),
    _serve's finally must STILL stop the guardian — otherwise _stop_subconscious
    is skipped and the motors are left energised. (rc 2 = crash path.)"""
    _patch_common(monkeypatch)

    class _RaisingGuardian(_FakeGuardian):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.stop_calls = 0

        def run(self):
            self.ran = True
            raise RuntimeError("startup blew up")

        def stop(self):
            self.stop_calls += 1

    monkeypatch.setattr(folded_app, "Guardian", _RaisingGuardian)
    app = folded_app.FoldedApp()
    assert app.run() == 2                       # crash -> rc 2
    g = _FakeGuardian.last
    assert g is not None and g.stop_calls >= 1  # teardown ran despite the raise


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


# ---- M77.1: media-released self-heal before connect ----------------------
#
# On 2026-06-05 the guardian crash-looped 4,324× because the daemon was left
# media_released, so ReachyMini() auto-selected WEBRTC → ConnectionRefused at
# construction. run() now POSTs /api/media/acquire (via ensure_media_acquired)
# AFTER the M77 gate and BEFORE ReachyMini(). _patch_common leaves the real
# ensure_media_acquired in place; we mock only the daemon HTTP at the urllib
# layer so the real ordering is exercised.

class _Resp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_run_reacquires_released_media_before_constructing_reachy(monkeypatch):
    """A daemon left media_released must be healed via POST /api/media/acquire
    BEFORE ReachyMini() is constructed — otherwise the constructor falls through
    to the WEBRTC backend and ConnectionRefused-crash-loops."""
    _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)

    events = []

    class _RecordingReachyMini(_FakeReachyMini):
        def __init__(self, *a, **k):
            events.append("construct")
            super().__init__(*a, **k)

    import reachy_mini
    monkeypatch.setattr(reachy_mini, "ReachyMini", _RecordingReachyMini)

    import json as _json

    def _fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else req
        if url.endswith("/status"):
            return _Resp(_json.dumps(
                {"available": False, "released": True, "no_media": False}
            ).encode())
        if url.endswith("/acquire"):
            events.append("acquire")
            return _Resp(b'{"status": "ok"}')
        raise AssertionError(url)

    from reachy_subconscious_expression_app.subconscious import service as _svc
    opener = type("O", (), {"open": staticmethod(_fake_urlopen)})()
    monkeypatch.setattr(_svc, "_http_opener", lambda: opener)
    _svc.reset_media_hold()

    app = folded_app.FoldedApp()
    assert app.run() == 0
    assert "acquire" in events and "construct" in events
    assert events.index("acquire") < events.index("construct")


def test_run_survives_media_acquire_failure(monkeypatch):
    """A transient daemon hiccup during the best-effort re-acquire must NOT
    crash the gate — the guardian must still come up."""
    _patch_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)
    _FakeGuardian.last = None

    def _boom(req, timeout=None):
        raise OSError("daemon hiccup")

    from reachy_subconscious_expression_app.subconscious import service as _svc
    opener = type("O", (), {"open": staticmethod(_boom)})()
    monkeypatch.setattr(_svc, "_http_opener", lambda: opener)
    _svc.reset_media_hold()

    app = folded_app.FoldedApp()
    assert app.run() == 0
    assert _FakeGuardian.last is not None and _FakeGuardian.last.ran is True


# ---- M63: run_injected — daemon-managed serving on a borrowed handle -------
#
# The daemon's app framework opens THE ReachyMini and injects it; the folded
# shell must serve on that handle without ever constructing its own, while
# still taking the file motor_lock as the cross-deploy-mode mutex (a live
# standalone deploy ⇒ refuse with rc 3, don't fight for the motors).

def _patch_injected_common(monkeypatch):
    """Like _patch_common but ReachyMini construction is FORBIDDEN."""
    import reachy_mini

    def _forbidden(*a, **k):
        raise AssertionError("run_injected constructed its own ReachyMini")

    monkeypatch.setattr(reachy_mini, "ReachyMini", _forbidden)

    def _no_wait(ev):
        raise AssertionError("run_injected must not gate on wait_for_daemon")

    monkeypatch.setattr(folded_app, "wait_for_daemon", _no_wait)
    locks = []

    def _lock(name=None):
        locks.append(name)
        return contextlib.nullcontext()

    monkeypatch.setattr(folded_app, "motor_lock", _lock)
    sinks = []
    monkeypatch.setattr(folded_app, "set_sink", lambda s: sinks.append(s))
    monkeypatch.setattr(folded_app, "reset_sink", lambda: None)
    return locks, sinks


def test_run_injected_serves_on_the_borrowed_handle(monkeypatch):
    locks, sinks = _patch_injected_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)

    injected = _FakeReachy()
    app = folded_app.FoldedApp()
    assert app.run_injected(injected) == 0

    g = _FakeGuardian.last
    assert g is not None and g.ran is True
    assert g.kwargs["reachy"] is injected
    assert isinstance(g.kwargs["conscious"], InProcessConsciousHook)
    assert len(sinks) == 1 and isinstance(sinks[0], MediaAudioSink)
    assert sinks[0]._reachy is injected
    # Cross-deploy-mode mutex still taken, under its own name.
    assert locks == ["daemon-app"]


def test_run_injected_returns_3_on_motor_lock_held(monkeypatch):
    _patch_injected_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)

    def _held(name=None):
        raise MotorLockHeld("standalone folded app still live")

    monkeypatch.setattr(folded_app, "motor_lock", _held)
    assert folded_app.FoldedApp().run_injected(_FakeReachy()) == 3


def test_run_injected_returns_0_if_stopped_before_serve(monkeypatch):
    _patch_injected_common(monkeypatch)
    monkeypatch.setattr(folded_app, "Guardian", _FakeGuardian)
    _FakeGuardian.last = None
    app = folded_app.FoldedApp()
    app.stop()
    assert app.run_injected(_FakeReachy()) == 0
    assert _FakeGuardian.last is None  # never wired a guardian


def test_run_injected_returns_2_on_crash(monkeypatch):
    _patch_injected_common(monkeypatch)

    class _Boom:
        def __init__(self, **kwargs):
            raise RuntimeError("wiring exploded")

    monkeypatch.setattr(folded_app, "Guardian", _Boom)
    assert folded_app.FoldedApp().run_injected(_FakeReachy()) == 2


def test_serve_recheck_wins_a_stop_construction_race(monkeypatch):
    """A stop() that lands between run_injected's top check and guardian
    construction must still stop the guardian (stop() only forwards to a
    guardian it can see; _serve re-checks once self._guardian is assigned)."""
    _patch_injected_common(monkeypatch)

    class _StoppableGuardian(_FakeGuardian):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.stop_calls = 0

        def stop(self):
            self.stop_calls += 1

    monkeypatch.setattr(folded_app, "Guardian", _StoppableGuardian)
    app = folded_app.FoldedApp()
    app._stop.set()  # simulate the race: flag set, guardian not yet built
    assert app._serve(_FakeReachy()) == 0
    g = _FakeGuardian.last
    # >= 1: the race-recheck stops it in the body; the _serve finally also calls
    # stop() unconditionally now (idempotent teardown-safety), so it may be 2.
    assert g is not None and g.stop_calls >= 1 and g.ran is True


@pytest.mark.parametrize("guardian_fails", [False, True])
def test_rover_wifi_worker_is_cancelled_on_app_exit(monkeypatch, guardian_fails):
    from reachy_subconscious_expression_app.integrations import rover_wifi

    _patch_common(monkeypatch)
    seen = {}

    class Worker:
        def join(self, timeout):
            assert seen["stop"].is_set()
            seen["joined"] = True

    def start(stop):
        seen["stop"] = stop
        return Worker()

    class Guardian(_FakeGuardian):
        def run(self):
            assert not seen["stop"].is_set()
            if guardian_fails:
                raise RuntimeError("guardian failure")
            return 0

    monkeypatch.setattr(rover_wifi, "start", start)
    monkeypatch.setattr(folded_app, "Guardian", Guardian)
    result = folded_app.FoldedApp().run_injected(_FakeReachy())
    assert result == (2 if guardian_fails else 0)
    assert seen["joined"]


@pytest.mark.parametrize("failure", ["start", "join"])
def test_rover_wifi_failure_preserves_guardian_cleanup(monkeypatch, failure):
    from reachy_subconscious_expression_app.integrations import rover_wifi

    _patch_common(monkeypatch)
    stopped = []

    class Guardian(_FakeGuardian):
        def stop(self):
            stopped.append(True)

    class Worker:
        def join(self, timeout):
            raise RuntimeError("join failure")

    def start(_stop):
        if failure == "start":
            raise RuntimeError("worker startup failure")
        return Worker()

    monkeypatch.setattr(rover_wifi, "start", start)
    monkeypatch.setattr(folded_app, "Guardian", Guardian)
    assert folded_app.FoldedApp().run_injected(_FakeReachy()) == 0
    assert stopped
