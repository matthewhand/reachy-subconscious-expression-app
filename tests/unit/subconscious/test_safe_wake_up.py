"""The subconscious must survive a slow daemon confirming ``wake_up()``.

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

    def wake_up(self):
        self.calls += 1
        if self.exc is not None:
            raise self.exc


def test_swallows_timeout():
    r = _Reachy(TimeoutError("Task did not complete in time."))
    service._safe_wake_up(r)  # must NOT raise
    assert r.calls == 1


def test_swallows_any_exception():
    r = _Reachy(RuntimeError("boom"))
    service._safe_wake_up(r)  # must NOT raise
    assert r.calls == 1


def test_passes_through_on_success():
    r = _Reachy()
    service._safe_wake_up(r)
    assert r.calls == 1
