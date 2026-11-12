"""The subconscious must survive a slow daemon confirming the wake pose.

Look-ahead uses ``goto_target`` (SDK home). This fake has no INIT import path
that succeeds as a full goto, so we fall back to ``wake_up()``; that call
must still swallow TimeoutError.

``ReachyMini.wake_up()`` waits only ~1.2 s for the daemon to confirm its pose
goto; under load it raises TimeoutError. Motors are already energized, so that
must never crash the subconscious (a crash respawns + re-poses = the "violent"
wake). ``_safe_wake_up`` swallows it.
"""

from __future__ import annotations

from reachy_subconscious_expression_app.subconscious import service


class _Reachy:
    def __init__(self, exc=None):
        self.exc = exc
        self.calls = 0
        self.disabled = []

    def goto_target(self, *a, **k):
        raise AttributeError("no INIT in this fake")

    def wake_up(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc

    def disable_motors(self, ids=None):
        self.disabled.append(list(ids) if ids else ["all"])


def test_swallows_timeout(monkeypatch):
    monkeypatch.setattr(service.antenna_mod, "allow_writes", lambda: False)
    r = _Reachy(TimeoutError("Task did not complete in time."))
    service._safe_wake_up(r)  # must NOT raise
    assert r.calls == 1
    assert r.disabled == [["left_antenna", "right_antenna"]]


def test_swallows_any_exception():
    r = _Reachy(RuntimeError("boom"))
    service._safe_wake_up(r)  # must NOT raise
    assert r.calls == 1


def test_passes_through_on_success():
    r = _Reachy()
    service._safe_wake_up(r)
    assert r.calls == 1


def test_look_ahead_uses_goto_home(monkeypatch):
    class Fake:
        def __init__(self):
            self.kw = None
        def goto_target(self, **kw):
            self.kw = kw
        def wake_up(self):
            raise AssertionError("wake_up should not run when goto works")

    monkeypatch.setattr(service, "_look_ahead_upright", lambda r, **_k: r.goto_target(
        head="HOME", antennas=[-0.1745, 0.1745], body_yaw=0.0, duration=2.0))
    r = Fake()
    service._safe_wake_up(r)
    assert r.kw is not None
    assert r.kw.get("body_yaw") == 0.0
    assert r.kw.get("duration") == 2.0
