"""Issue #56: urgent-notify wake imported a module that does not exist
(``guardian.state_machine``), so every tick raised ImportError at DEBUG and
an urgent notification never woke a sleeping robot."""

from __future__ import annotations

from types import SimpleNamespace

from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.subconscious.state_machine import State


def _g(state):
    g = orch.Guardian.__new__(orch.Guardian)
    g.state = SimpleNamespace(current=state)
    g._estop_latched = False
    g._sleep_locked = lambda: False
    g.calls = []
    g.wake = lambda **k: g.calls.append(("wake", k))
    g._restore_volume_on_wake = lambda **k: g.calls.append(("vol", k))
    return g


def test_urgent_notify_wakes_sleeping_robot(monkeypatch):
    import reachy_subconscious_expression_app.notifications as n
    monkeypatch.setattr(n, "peek_has_urgent", lambda: True)
    g = _g(State.SLEEPING)
    g._reconcile_urgent_notify_wake()
    assert g.calls == [("wake", {"reason": "urgent_notify",
                                 "start_conversation": False}),
                       ("vol", {"force": True})]


def test_no_wake_when_awake_or_nothing_urgent(monkeypatch):
    import reachy_subconscious_expression_app.notifications as n
    monkeypatch.setattr(n, "peek_has_urgent", lambda: True)
    g = _g(State.IDLE)
    g._reconcile_urgent_notify_wake()
    assert g.calls == []
    monkeypatch.setattr(n, "peek_has_urgent", lambda: False)
    g = _g(State.SLEEPING)
    g._reconcile_urgent_notify_wake()
    assert g.calls == []
