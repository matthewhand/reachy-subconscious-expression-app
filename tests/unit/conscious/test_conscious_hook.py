"""M62 — InProcessConsciousHook: conv loop in a thread, not systemd."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock

import reachy_subconscious_expression_app.conscious.hook as hook_mod
from reachy_subconscious_expression_app.conscious.hook import InProcessConsciousHook


class _FakeConvManager:
    """Stand-in ConvManager whose run() blocks until stop_event is set."""

    instances: list["_FakeConvManager"] = []

    def __init__(self, *, reachy, queue, stop_event, settings_app=None,
                 instance_path=None):
        self.reachy = reachy
        self.queue = queue
        self.stop_event = stop_event
        self.ran = threading.Event()
        _FakeConvManager.instances.append(self)

    def run(self):
        self.ran.set()
        self.stop_event.wait()


def _hook(monkeypatch):
    _FakeConvManager.instances = []
    monkeypatch.setattr(hook_mod, "ConvManager", _FakeConvManager)
    return InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock(),
                                  join_timeout_s=2.0)


def test_start_spins_thread_and_is_active(monkeypatch):
    h = _hook(monkeypatch)
    assert h.is_active() is False
    h.start()
    assert _FakeConvManager.instances[0].ran.wait(timeout=2.0)
    assert h.is_active() is True
    h.stop()
    assert h.is_active() is False


def test_double_start_is_idempotent(monkeypatch):
    h = _hook(monkeypatch)
    h.start()
    _FakeConvManager.instances[0].ran.wait(timeout=2.0)
    h.start()  # second start while alive -> ignored
    assert len(_FakeConvManager.instances) == 1
    h.stop()


def test_stop_when_not_running_is_safe(monkeypatch):
    h = _hook(monkeypatch)
    h.stop()  # must not raise
    assert h.is_active() is False


def test_stop_sets_event_and_joins(monkeypatch):
    h = _hook(monkeypatch)
    h.start()
    mgr = _FakeConvManager.instances[0]
    mgr.ran.wait(timeout=2.0)
    h.stop()
    assert mgr.stop_event.is_set()


def test_crash_in_run_is_swallowed(monkeypatch):
    _FakeConvManager.instances = []

    class _Boom:
        def __init__(self, **k):
            self.stop_event = k["stop_event"]

        def run(self):
            raise RuntimeError("conv crash")

    monkeypatch.setattr(hook_mod, "ConvManager", _Boom)
    h = InProcessConsciousHook(reachy=MagicMock(), queue=MagicMock())
    h.start()
    # thread should die on its own; give it a moment, then is_active False.
    for _ in range(100):
        if not h.is_active():
            break
        time.sleep(0.01)
    assert h.is_active() is False
