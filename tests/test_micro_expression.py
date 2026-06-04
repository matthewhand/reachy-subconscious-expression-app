"""Contract tests for M87 — time-based micro-expression layer.

Everything is injected so the tests are deterministic: a fake monotonic clock,
boolean gate lambdas, and a capturing selector — NO real randomness and NO real
time. We assert the gate logic (fires only when engaged + idle + not-suppressed
+ interval elapsed + not the very first call), that the enqueued desire carries
a primitive from the rotation, that the weighted rotation favours uh_huh_tilt,
and that selector / enqueue exceptions are swallowed.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious.micro_expression import (
    DEFAULT_MICRO_EXPR_INTERVAL_S,
    MICRO_EXPRESSION_ROTATION,
    MICRO_EXPR_INTERVAL_ENV,
    MicroExpressionEmitter,
)

ROTATION_NAMES = {name for name, _w in MICRO_EXPRESSION_ROTATION}


class FakeClock:
    """A monotonic clock we can advance by hand."""

    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class CapturingSelector:
    """Deterministic selector. Records the (names, weights) it was handed and
    returns a fixed name (default: the first in the rotation)."""

    def __init__(self, choice: str = "uh_huh_tilt") -> None:
        self.choice = choice
        self.calls: list[tuple[list[str], list[int]]] = []

    def __call__(self, names, weights) -> str:
        self.calls.append((list(names), list(weights)))
        return self.choice


def _make_emitter(
    *,
    clock: FakeClock,
    enqueued: list[MotionDesire],
    engaged: bool = True,
    suppressed: bool = False,
    idle: bool = True,
    selector: CapturingSelector | None = None,
) -> MicroExpressionEmitter:
    return MicroExpressionEmitter(
        enqueue=enqueued.append,
        now=clock,
        engaged_fn=lambda: engaged,
        suppressed_fn=lambda: suppressed,
        queue_idle_fn=lambda: idle,
        selector=selector or CapturingSelector(),
    )


# ---- happy path -----------------------------------------------------------

def test_fires_once_when_engaged_idle_not_suppressed_interval_elapsed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_emitter(clock=clock, enqueued=enqueued, selector=sel)

    em.step()  # first call only seeds `last` — must NOT fire
    assert enqueued == []

    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # interval elapsed, all gates open — fires exactly once

    assert len(enqueued) == 1
    d = enqueued[0]
    assert isinstance(d, MotionDesire)
    # Carries exactly one primitive, drawn from the rotation.
    assert d.primitives and d.primitives[0] in ROTATION_NAMES
    # Small warm acknowledging beat per the design.
    assert d.source == "ambient"
    assert d.intent == "acknowledge"
    assert d.prosody == "warm"
    assert d.intensity == pytest.approx(0.2)
    assert d.duration_hint_s == pytest.approx(0.6)


def test_throttles_to_one_per_interval(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # fire #1
    assert len(enqueued) == 1

    # A tick immediately after must NOT fire again (interval not re-elapsed).
    clock.advance(0.1)
    em.step()
    assert len(enqueued) == 1

    # After another full interval it fires again.
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()
    assert len(enqueued) == 2


# ---- gates that must suppress firing --------------------------------------

def test_does_not_fire_on_first_call_even_if_interval_would_be_elapsed(monkeypatch):
    """The very first step() seeds `last` and never fires, regardless of clock."""
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)

    em.step()
    assert enqueued == []


def test_does_not_fire_when_not_engaged(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued, engaged=False)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 5)
    em.step()
    assert enqueued == []


def test_does_not_fire_when_suppressed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued, suppressed=True)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 5)
    em.step()
    assert enqueued == []


def test_does_not_fire_when_queue_busy(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued, idle=False)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 5)
    em.step()
    assert enqueued == []


def test_does_not_fire_when_interval_not_elapsed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S - 0.5)  # not quite there
    em.step()
    assert enqueued == []


def test_env_override_interval_respected(monkeypatch):
    """REACHY_MICRO_EXPR_INTERVAL_S is read at call time."""
    monkeypatch.setenv(MICRO_EXPR_INTERVAL_ENV, "30")
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)

    em.step()  # seed
    # Past the default but short of the 30 s override — must NOT fire.
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 1)
    em.step()
    assert enqueued == []

    # Past the override — fires.
    clock.advance(30)
    em.step()
    assert len(enqueued) == 1


# ---- weighted rotation ----------------------------------------------------

def test_weighted_rotation_favours_uh_huh_tilt(monkeypatch):
    """The selector is handed all three names with uh_huh_tilt weighted heaviest."""
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_emitter(clock=clock, enqueued=enqueued, selector=sel)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # fires, calling the selector once

    assert len(sel.calls) == 1
    names, weights = sel.calls[0]
    # All three listening moves are offered.
    assert set(names) == {"uh_huh_tilt", "simple_nod", "side_glance_flick"}
    assert "uh_huh_tilt" in names
    # uh_huh_tilt carries the single largest weight.
    by_name = dict(zip(names, weights))
    assert by_name["uh_huh_tilt"] == max(weights)
    assert by_name["uh_huh_tilt"] > by_name["simple_nod"]
    assert by_name["uh_huh_tilt"] > by_name["side_glance_flick"]


def test_rotation_constant_shape_and_primary():
    """Module constant is the tunable source of truth: 3 weighted entries,
    uh_huh_tilt primary at the largest weight."""
    names = [n for n, _w in MICRO_EXPRESSION_ROTATION]
    weights = dict(MICRO_EXPRESSION_ROTATION)
    assert set(names) == {"uh_huh_tilt", "simple_nod", "side_glance_flick"}
    assert weights["uh_huh_tilt"] == max(weights.values())
    assert weights["uh_huh_tilt"] > weights["simple_nod"]
    assert weights["uh_huh_tilt"] > weights["side_glance_flick"]


# ---- never raises ---------------------------------------------------------

def test_selector_exception_is_swallowed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []

    def boom(_names, _weights):
        raise RuntimeError("selector blew up")

    em = MicroExpressionEmitter(
        enqueue=enqueued.append,
        now=clock,
        engaged_fn=lambda: True,
        suppressed_fn=lambda: False,
        queue_idle_fn=lambda: True,
        selector=boom,
    )

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # selector raises — must be swallowed, nothing enqueued
    assert enqueued == []


def test_enqueue_exception_is_swallowed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()

    def boom(_desire):
        raise RuntimeError("queue blew up")

    em = MicroExpressionEmitter(
        enqueue=boom,
        now=clock,
        engaged_fn=lambda: True,
        suppressed_fn=lambda: False,
        queue_idle_fn=lambda: True,
        selector=CapturingSelector(),
    )

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # enqueue raises — must be swallowed (no exception propagates)


def test_enqueue_failure_does_not_consume_interval(monkeypatch):
    """A failed enqueue must not advance `last`, so the next tick can retry
    immediately rather than eating a full interval of silence."""
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    calls = {"n": 0}
    enqueued: list[MotionDesire] = []

    def flaky(desire):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("transient")
        enqueued.append(desire)

    em = MicroExpressionEmitter(
        enqueue=flaky,
        now=clock,
        engaged_fn=lambda: True,
        suppressed_fn=lambda: False,
        queue_idle_fn=lambda: True,
        selector=CapturingSelector(),
    )

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()  # attempt #1 raises, swallowed, `last` NOT advanced
    assert enqueued == []
    # No clock advance: because `last` wasn't moved, the interval is still
    # satisfied and the retry succeeds on the very next tick.
    em.step()
    assert len(enqueued) == 1
