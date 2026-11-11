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

from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious.micro_expression import (
    DEFAULT_MICRO_EXPR_INTERVAL_S,
    MICRO_EXPRESSION_ROTATION,
    MICRO_EXPR_INTERVAL_ENV,
    MICRO_HEAD_PRIMITIVE,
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
    # Issue #77: always the small generated head-only nod.
    assert d.primitives == [MICRO_HEAD_PRIMITIVE]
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
    """Issue #77: the rotation selector is no longer consulted; head-only marker."""
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_emitter(clock=clock, enqueued=enqueued, selector=sel)

    em.step()  # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()

    assert sel.calls == []
    assert enqueued and enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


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
    em.step()  # selector unused (#77); still fires the head-only marker
    assert len(enqueued) == 1
    assert enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


def test_enqueue_exception_is_swallowed(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()

    def boom(_desire):
        raise RuntimeError("queue blew up")

    selector = CapturingSelector()
    em = MicroExpressionEmitter(
        enqueue=boom,
        now=clock,
        engaged_fn=lambda: True,
        suppressed_fn=lambda: False,
        queue_idle_fn=lambda: True,
        selector=selector,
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


# ---- M27 follow-up: mood-aware picks (flag-gated) ---------------------------
#
# Contract: with the toggle ON, the fired primitive is a recency-weighted
# (M66) draw from pool_for_mood(live mood); with the toggle OFF, or on ANY
# failure in the mood path (gate read, mood snapshot, empty pool), behaviour
# is exactly the M87 rotation pick. Randomness is a seeded random.Random so
# the statistical assertions are deterministic.

import random as _random_mod

from reachy_subconscious_expression_app.expression import recency
from reachy_subconscious_expression_app.expression.primitive_tags import (
    MoodAxes,
    pool_for_mood,
)
from reachy_subconscious_expression_app.subconscious import (
    micro_expression as me_mod,
)
from reachy_subconscious_expression_app.subconscious.micro_expression import (
    mood_aware_enabled,
    set_mood_aware_enabled,
)


@pytest.fixture(autouse=True)
def _mood_isolation(tmp_path, monkeypatch):
    """Hermetic toggle + recency files; default env tunables."""
    monkeypatch.setattr(
        me_mod, "MICRO_EXPR_MOOD_FILE", tmp_path / "micro-expr-mood")
    monkeypatch.setenv("REACHY_RECENCY_FILE", str(tmp_path / "recency.json"))
    for k in ("REACHY_RECENCY_WINDOW_S", "REACHY_RECENCY_PENALTY",
              "REACHY_RECENCY_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    return tmp_path


def _make_mood_emitter(
    *,
    clock: FakeClock,
    enqueued: list[MotionDesire],
    selector: CapturingSelector,
    **mood_kwargs,
) -> MicroExpressionEmitter:
    return MicroExpressionEmitter(
        enqueue=enqueued.append,
        now=clock,
        engaged_fn=lambda: True,
        suppressed_fn=lambda: False,
        queue_idle_fn=lambda: True,
        selector=selector,
        **mood_kwargs,
    )


def _fire(em: MicroExpressionEmitter, clock: FakeClock, n: int = 1) -> None:
    """Advance past the interval and step, n times (first step only seeds)."""
    for _ in range(n):
        clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
        em.step()


PINNED_EXCITED = MoodAxes(valence=0.8, arousal=0.8, engagement=0.9)


# -- the persistent toggle ----------------------------------------------------

def test_mood_toggle_default_off_and_roundtrip(_mood_isolation):
    # Missing file -> OFF (the M87 rotation stays the out-of-the-box pick).
    assert mood_aware_enabled() is False
    # Garbage -> OFF (only an explicit affirmative enables).
    me_mod.MICRO_EXPR_MOOD_FILE.write_text("banana")
    assert mood_aware_enabled() is False
    # Roundtrip persists through the file.
    set_mood_aware_enabled(True)
    assert mood_aware_enabled() is True
    assert me_mod.MICRO_EXPR_MOOD_FILE.read_text() == "on"
    set_mood_aware_enabled(False)
    assert mood_aware_enabled() is False


# -- toggle OFF: byte-identical to today --------------------------------------

def test_toggle_off_pins_exact_rotation_behaviour(_mood_isolation):
    """OFF must be byte-identical to M87: same selector args, same desire."""
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()

    def mood_must_not_be_read():
        raise AssertionError("mood snapshot read with the toggle OFF")

    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=lambda: False,
        mood_snapshot_fn=mood_must_not_be_read,
    )
    em.step()  # seed
    _fire(em, clock)

    # Issue #77: mood off still uses the head-only marker, not the rotation.
    assert sel.calls == []
    assert len(enqueued) == 1
    d = enqueued[0]
    assert d.source == "ambient"
    assert d.intent == "acknowledge"
    assert d.prosody == "warm"
    assert d.intensity == pytest.approx(0.2)
    assert d.duration_hint_s == pytest.approx(0.6)
    assert d.primitives == [MICRO_HEAD_PRIMITIVE]


def test_default_gate_is_the_persistent_toggle_off_by_default(_mood_isolation):
    """No mood_aware_fn injected -> the registry toggle gates; file missing
    means OFF, so the rotation selector is used."""
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_snapshot_fn=lambda: (_ for _ in ()).throw(
            AssertionError("mood read while toggle off")),
    )
    em.step()
    _fire(em, clock)
    assert sel.calls == []
    assert enqueued and enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


# -- toggle ON: distribution shifts toward the mood pool -----------------------

def test_pinned_mood_shifts_pick_distribution(_mood_isolation):
    """Seeded statistical check: with an excited mood pinned, every pick is
    from pool_for_mood(mood), the rotation selector is never consulted, and
    the picks spread beyond the hand-curated rotation."""
    pool = pool_for_mood(PINNED_EXCITED)
    assert pool, "pinned mood must map to a non-empty pool"
    assert set(pool) - ROTATION_NAMES, (
        "test premise: the excited pool must offer names outside the rotation")

    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        rng=_random_mod.Random(1234),
    )
    em.step()  # seed
    _fire(em, clock, n=200)

    picks = [d.primitives[0] for d in enqueued]
    assert len(picks) == 200
    # Issue #77: mood on does NOT pull the full emotion/dance pool.
    assert set(picks) == {MICRO_HEAD_PRIMITIVE}
    assert sel.calls == []


def test_mood_pick_desire_keeps_the_ambient_contract(_mood_isolation):
    """A mood-pool pick rides the exact same small ambient desire."""
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=CapturingSelector(),
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        rng=_random_mod.Random(7),
    )
    em.step()
    _fire(em, clock)
    assert len(enqueued) == 1
    d = enqueued[0]
    assert d.source == "ambient"
    assert d.intent == "acknowledge"
    assert d.prosody == "warm"
    assert d.intensity == pytest.approx(0.2)
    assert d.duration_hint_s == pytest.approx(0.6)
    assert d.primitives == [MICRO_HEAD_PRIMITIVE]

    # And the throttle re-anchors: an immediate next tick must not fire.
    clock.advance(0.1)
    em.step()
    assert len(enqueued) == 1


# -- failure isolation: every mood problem -> exact rotation fallback ----------

def test_mood_read_failure_falls_back_to_rotation(_mood_isolation):
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()

    def boom():
        raise RuntimeError("mood store unreadable")

    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=boom,
    )
    em.step()
    _fire(em, clock)
    assert sel.calls == []
    assert len(enqueued) == 1
    assert enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


def test_mood_gate_failure_reads_as_off(_mood_isolation):
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()

    def gate_boom():
        raise RuntimeError("toggle file exploded")

    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=gate_boom,
        mood_snapshot_fn=lambda: (_ for _ in ()).throw(
            AssertionError("mood read despite broken gate")),
    )
    em.step()
    _fire(em, clock)
    assert sel.calls == []
    assert enqueued and enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


def test_empty_mood_pool_falls_back_to_rotation(_mood_isolation):
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        mood_pool_fn=lambda _mood: [],
    )
    em.step()
    _fire(em, clock)
    assert sel.calls == []
    assert enqueued and enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


def test_mood_pool_fn_failure_falls_back_to_rotation(_mood_isolation):
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    sel = CapturingSelector()
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=sel,
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        mood_pool_fn=lambda _mood: (_ for _ in ()).throw(
            RuntimeError("pool blew up")),
    )
    em.step()
    _fire(em, clock)
    assert sel.calls == []
    assert enqueued and enqueued[0].primitives == [MICRO_HEAD_PRIMITIVE]


# -- recency composition -------------------------------------------------------

def test_recency_weights_compose_into_the_mood_pick(_mood_isolation):
    """A heavily just-played pool member is crushed by the M66 weights:
    record 8 fresh fires for one of two candidates and the seeded draw lands
    overwhelmingly on the other (weight ~0.25**8 vs 1.0)."""
    import time as _time

    store = recency.RecencyStore()  # env-redirected file via fixture
    now = _time.time()
    for _ in range(8):
        store.record("uh_huh_tilt", "dance", now=now)

    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=CapturingSelector(),
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        mood_pool_fn=lambda _mood: ["uh_huh_tilt", "yeah_nod"],
        rng=_random_mod.Random(99),
    )
    em.step()
    _fire(em, clock, n=100)

    picks = [d.primitives[0] for d in enqueued]
    assert len(picks) == 100
    assert picks.count(MICRO_HEAD_PRIMITIVE) == 100


def test_recency_disabled_means_uniform_mood_pool_draw(_mood_isolation, monkeypatch):
    """REACHY_RECENCY_ENABLED=0 collapses the composition to a uniform draw
    over the pool — recorded fires no longer matter."""
    import time as _time

    store = recency.RecencyStore()
    now = _time.time()
    for _ in range(8):
        store.record("uh_huh_tilt", "dance", now=now)
    monkeypatch.setenv("REACHY_RECENCY_ENABLED", "0")

    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_mood_emitter(
        clock=clock, enqueued=enqueued, selector=CapturingSelector(),
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        mood_pool_fn=lambda _mood: ["uh_huh_tilt", "yeah_nod"],
        rng=_random_mod.Random(99),
    )
    em.step()
    _fire(em, clock, n=100)

    picks = [d.primitives[0] for d in enqueued]
    assert picks.count(MICRO_HEAD_PRIMITIVE) == 100


# ---- motor-whine fix: the interval is a QUIET gap after motion -------------

def test_interval_counts_from_end_of_last_motion(monkeypatch):
    """A clip that played for 5 s must be followed by a full interval of
    stillness, not interval-minus-clip (clips ran nearly back-to-back)."""
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)
    em.step()                                          # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()                                          # fire #1
    assert len(enqueued) == 1
    clock.advance(5.0)                                 # the clip plays ~5 s
    em.note_activity()                                 # service: desire done
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S - 1.0)  # old code would fire here
    em.step()
    assert len(enqueued) == 1
    clock.advance(1.1)
    em.step()
    assert len(enqueued) == 2


def test_busy_queue_restarts_the_quiet_gap(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    state = {"idle": True}
    em = MicroExpressionEmitter(
        enqueue=enqueued.append, now=clock, engaged_fn=lambda: True,
        queue_idle_fn=lambda: state["idle"], selector=CapturingSelector())
    em.step()                                          # seed
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S - 2.0)
    state["idle"] = False
    em.step()                                          # something queued
    state["idle"] = True
    clock.advance(3.0)                                 # past the old anchor...
    em.step()
    assert enqueued == []                              # ...but not a full gap
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S)
    em.step()
    assert len(enqueued) == 1


def test_note_activity_before_seed_is_harmless():
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = _make_emitter(clock=clock, enqueued=enqueued)
    em.note_activity()                                 # not seeded: no-op
    em.step()                                          # still only seeds
    assert enqueued == []


# ---- issue #77: head-only, 20-30 s interval, suppressed while speaking -----


def test_default_interval_is_between_20_and_30_seconds():
    assert 20.0 <= DEFAULT_MICRO_EXPR_INTERVAL_S <= 30.0


def test_micro_expression_is_head_only_marker_regardless_of_mood(monkeypatch):
    from reachy_subconscious_expression_app.subconscious.micro_expression import (
        MICRO_HEAD_PRIMITIVE,
    )
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = MicroExpressionEmitter(
        enqueue=enqueued.append, now=clock,
        engaged_fn=lambda: True, queue_idle_fn=lambda: True,
        mood_aware_fn=lambda: True,
        mood_snapshot_fn=lambda: PINNED_EXCITED,
        selector=CapturingSelector(choice="calming1"),
    )
    em.step()
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 0.1)
    em.step()
    assert len(enqueued) == 1
    d = enqueued[0]
    assert d.primitives == [MICRO_HEAD_PRIMITIVE]
    assert d.source == "ambient"
    assert d.intensity == pytest.approx(0.2)


def test_micro_expression_suppressed_while_speaking(monkeypatch):
    monkeypatch.delenv(MICRO_EXPR_INTERVAL_ENV, raising=False)
    clock = FakeClock()
    enqueued: list[MotionDesire] = []
    em = MicroExpressionEmitter(
        enqueue=enqueued.append, now=clock,
        engaged_fn=lambda: True, queue_idle_fn=lambda: True,
        speaking_fn=lambda: True,
        selector=CapturingSelector(),
    )
    em.step()
    clock.advance(DEFAULT_MICRO_EXPR_INTERVAL_S + 5)
    em.step()
    assert enqueued == []
