"""Issue #56: urgent-notify wake imported a module that does not exist
(``guardian.state_machine``), so every tick raised ImportError at DEBUG and
an urgent notification never woke a sleeping robot.

Issue #54/#56 integration: ``_estop_latched`` is a method on the real
Guardian. ``getattr(self, "_estop_latched", False)`` returned the bound
method (always truthy) and permanently blocked this reconcile. Tests must
not shadow it with a bool attribute.
"""

from __future__ import annotations

import threading
from types import SimpleNamespace

from reachy_subconscious_expression_app.guardian import orchestrator as orch
from reachy_subconscious_expression_app.subconscious.state_machine import State


def _g(state, *, estop: bool = False):
    g = orch.Guardian.__new__(orch.Guardian)
    g.state = SimpleNamespace(current=state)
    g._motor_estop = threading.Event()
    if estop:
        g._motor_estop.set()
    # Bind the real method so getattr/call semantics match production.
    g._estop_latched = orch.Guardian._estop_latched.__get__(g, orch.Guardian)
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


def test_urgent_notify_blocked_while_estopped(monkeypatch):
    """Regression: bound ``_estop_latched`` method must not be treated as True
    merely by existing — only when the latch is set."""
    import reachy_subconscious_expression_app.notifications as n
    monkeypatch.setattr(n, "peek_has_urgent", lambda: True)
    g = _g(State.SLEEPING, estop=True)
    g._reconcile_urgent_notify_wake()
    assert g.calls == []
    g._motor_estop.clear()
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
