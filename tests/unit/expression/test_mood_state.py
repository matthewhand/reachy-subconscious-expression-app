"""M27 v2 — live mood state contract tests."""

from __future__ import annotations

import time

import pytest

from reachy_subconscious_expression_app.expression.mood_state import (
    BASELINE,
    MOOD_DELTAS,
    MoodState,
    record_event,
)
from reachy_subconscious_expression_app.expression.primitive_tags import MoodAxes


@pytest.fixture
def state(tmp_path):
    return MoodState(state_path=tmp_path / "mood.json")


def test_initial_state_is_baseline(state):
    s = state.snapshot()
    assert s.valence == BASELINE.valence
    assert s.arousal == BASELINE.arousal
    assert s.engagement == BASELINE.engagement


def test_event_nudges_in_correct_direction(state):
    s = state.on_event(valence_delta=+0.5)
    assert s.valence > BASELINE.valence
    assert s.valence == pytest.approx(0.5, abs=1e-3)


def test_event_clamps_to_valid_range(state):
    state.on_event(valence_delta=+5.0)  # way over
    s = state.snapshot()
    assert s.valence <= 1.0

    state.on_event(valence_delta=-10.0)  # way under
    s = state.snapshot()
    assert s.valence >= -1.0


def test_engagement_clamps_to_0_1(state):
    """Engagement is on [0, 1], not [-1, 1] like valence/arousal."""
    state.on_event(engagement_delta=-10.0)
    assert state.snapshot().engagement >= 0.0
    state.on_event(engagement_delta=+10.0)
    assert state.snapshot().engagement <= 1.0


def test_decay_pulls_toward_baseline_over_time(tmp_path):
    """A spike should decay back toward baseline; verifiable in <0.1 s with short half-life."""
    s = MoodState(state_path=tmp_path / "m.json", decay_halflife_s=0.05)
    s.on_event(valence_delta=+0.8)
    immediately = s.snapshot().valence
    assert immediately > 0.5  # full spike basically retained
    time.sleep(0.2)  # 4 half-lives — should be ~93% decayed
    later = s.snapshot().valence
    assert later < immediately
    assert later == pytest.approx(0.0, abs=0.1)


def test_decay_is_continuous_not_step(tmp_path):
    """Each snapshot() applies fractional decay since the last access."""
    s = MoodState(state_path=tmp_path / "m.json", decay_halflife_s=0.1)
    s.on_event(valence_delta=+1.0)
    v0 = s.snapshot().valence
    time.sleep(0.05)
    v1 = s.snapshot().valence
    time.sleep(0.05)
    v2 = s.snapshot().valence
    assert v0 > v1 > v2  # monotonic decay


def test_idle_tick_lowers_arousal_and_engagement(state):
    start_a = state.snapshot().arousal
    start_e = state.snapshot().engagement
    for _ in range(5):
        state.on_idle_tick()
    end_a = state.snapshot().arousal
    end_e = state.snapshot().engagement
    assert end_a < start_a
    assert end_e < start_e


def test_reset_to_baseline(state):
    state.on_event(valence_delta=+0.9, arousal_delta=+0.9)
    state.reset_to_baseline()
    s = state.snapshot()
    assert s.valence == BASELINE.valence
    assert s.arousal == BASELINE.arousal


def test_persistence_across_instances(tmp_path):
    p = tmp_path / "m.json"
    a = MoodState(state_path=p)
    a.on_event(valence_delta=+0.7)
    saved = a.snapshot().valence
    # New instance, same file → should pick up the saved state
    b = MoodState(state_path=p)
    assert b.snapshot().valence == pytest.approx(saved, abs=1e-3)


def test_corrupt_state_file_falls_back_to_baseline(tmp_path):
    p = tmp_path / "m.json"
    p.write_text("{not json")
    s = MoodState(state_path=p)
    assert s.snapshot().valence == BASELINE.valence


def test_mood_deltas_table_covers_expected_events():
    """Every documented event kind should be in MOOD_DELTAS."""
    for kind in ("wake", "user_speaks", "tool_call_succeeded",
                 "tool_call_failed", "milestone_done", "going_to_sleep"):
        assert kind in MOOD_DELTAS


def test_mood_deltas_have_valid_keys():
    for kind, deltas in MOOD_DELTAS.items():
        assert set(deltas) <= {"valence_delta", "arousal_delta", "engagement_delta",
                                "valence", "arousal", "engagement"}
        # Either explicit _delta keys or shorthand — record_event passes them
        # as kwargs to on_event(), which uses *_delta keyword names.


def test_record_event_unknown_kind_returns_none(monkeypatch):
    from reachy_subconscious_expression_app.expression import mood_state as ms
    # Force a fresh default so prior test state doesn't bleed in
    monkeypatch.setattr(ms, "_DEFAULT", None)
    assert record_event("not_a_real_event_kind") is None


def test_default_state_singleton():
    from reachy_subconscious_expression_app.expression.mood_state import default_state
    a = default_state()
    b = default_state()
    assert a is b


def test_record_event_actually_applies_mood_delta(tmp_path, monkeypatch):
    """End-to-end: record_event('milestone_done') should boost valence + engagement."""
    from reachy_subconscious_expression_app.expression import mood_state as ms
    fresh = MoodState(state_path=tmp_path / "m.json")
    fresh.reset_to_baseline()
    monkeypatch.setattr(ms, "_DEFAULT", fresh)
    before = ms.default_state().snapshot()
    result = ms.record_event("milestone_done")
    assert result is not None
    after = ms.default_state().snapshot()
    assert after.valence > before.valence
    assert after.engagement > before.engagement


def test_record_event_for_every_documented_kind(tmp_path, monkeypatch):
    """Every kind in MOOD_DELTAS must be record_event()-callable without TypeError."""
    from reachy_subconscious_expression_app.expression import mood_state as ms
    fresh = MoodState(state_path=tmp_path / "m.json")
    monkeypatch.setattr(ms, "_DEFAULT", fresh)
    for kind in MOOD_DELTAS:
        result = ms.record_event(kind)
        assert result is not None, f"record_event({kind!r}) returned None"


# ---- M27 finish: injectable clock — deterministic decay curves --------------


class FakeClock:
    """A hand-cranked monotonic clock for deterministic decay tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, dt: float) -> None:
        self.now += dt


@pytest.fixture
def clocked(tmp_path):
    clock = FakeClock()
    state = MoodState(state_path=tmp_path / "m.json",
                      decay_halflife_s=90.0, clock=clock)
    return state, clock


def test_injected_clock_no_time_no_decay(clocked):
    state, clock = clocked
    state.on_event(valence_delta=+0.8)
    # Many reads, zero elapsed time -> value pinned exactly.
    for _ in range(5):
        assert state.snapshot().valence == pytest.approx(0.8, abs=1e-9)


def test_one_halflife_halves_distance_to_baseline(clocked):
    state, clock = clocked
    state.on_event(valence_delta=+0.8)
    clock.advance(90.0)  # exactly one half-life
    assert state.snapshot().valence == pytest.approx(0.4, abs=1e-6)


def test_decay_curve_follows_exponential(clocked):
    """Spot-check the curve at 0.5/1/2/4 half-lives."""
    state, clock = clocked
    state.on_event(valence_delta=+1.0)
    expected = {45.0: 2 ** -0.5, 90.0: 0.5, 180.0: 0.25, 360.0: 0.0625}
    elapsed = 0.0
    for t, frac in sorted(expected.items()):
        clock.advance(t - elapsed)
        elapsed = t
        assert state.snapshot().valence == pytest.approx(frac, abs=1e-6), t


def test_decay_is_lazy_split_reads_equal_single_read(tmp_path):
    """Two reads at +45s +45s land exactly where one read at +90s does —
    the lazy on-read decay must not depend on read cadence."""
    c1, c2 = FakeClock(), FakeClock()
    s1 = MoodState(state_path=tmp_path / "a.json", decay_halflife_s=90.0, clock=c1)
    s2 = MoodState(state_path=tmp_path / "b.json", decay_halflife_s=90.0, clock=c2)
    s1.on_event(valence_delta=+0.8)
    s2.on_event(valence_delta=+0.8)
    c1.advance(45.0); s1.snapshot()
    c1.advance(45.0)
    c2.advance(90.0)
    assert s1.snapshot().valence == pytest.approx(s2.snapshot().valence, abs=1e-9)


def test_long_idle_read_lands_on_baseline_all_axes(clocked):
    """The 'idle update' is the lazy decay: after a long quiet stretch the
    very next read reports ~baseline on every axis — no ticker thread."""
    state, clock = clocked
    state.on_event(valence_delta=+0.9, arousal_delta=+0.9, engagement_delta=+0.5)
    clock.advance(3600.0)  # an hour of nothing
    s = state.snapshot()
    assert s.valence == pytest.approx(BASELINE.valence, abs=1e-6)
    assert s.arousal == pytest.approx(BASELINE.arousal, abs=1e-6)
    assert s.engagement == pytest.approx(BASELINE.engagement, abs=1e-6)


def test_event_after_idle_applies_decay_before_nudge(clocked):
    """on_event() also settles pending decay first, so a fresh spike rides on
    the decayed value, not the stale one."""
    state, clock = clocked
    state.on_event(valence_delta=+0.8)
    clock.advance(90.0)  # decayed to 0.4 internally
    s = state.on_event(valence_delta=+0.1)
    assert s.valence == pytest.approx(0.5, abs=1e-6)


# ---- M27 finish: persisted-state load clamping -------------------------------


def test_load_clamps_out_of_range_values(tmp_path):
    import json as _json
    p = tmp_path / "m.json"
    p.write_text(_json.dumps(
        {"valence": 5.0, "arousal": -9.0, "engagement": 3.0}))
    s = MoodState(state_path=p, clock=FakeClock())
    snap = s.snapshot()
    assert snap.valence == 1.0
    assert snap.arousal == -1.0
    assert snap.engagement == 1.0


def test_load_clamps_engagement_lower_bound_to_zero(tmp_path):
    import json as _json
    p = tmp_path / "m.json"
    p.write_text(_json.dumps({"engagement": -2.0}))
    s = MoodState(state_path=p, clock=FakeClock())
    assert s.snapshot().engagement == 0.0


# ---- M27 finish: rule-based conv-turn sentiment -------------------------------

from reachy_subconscious_expression_app.expression.mood_state import (  # noqa: E402
    classify_turn_sentiment,
    record_user_turn,
)


@pytest.mark.parametrize("text", [
    "thank you so much",
    "thanks!",
    "good robot",
    "good job little buddy",
    "well done",
    "that was awesome",
    "you're amazing",
    "I love you",
    "i like this",
    "nice, very clever",
])
def test_sentiment_compliments(text):
    assert classify_turn_sentiment(text) == "user_compliment"


@pytest.mark.parametrize("text", [
    "bad robot",
    "stop it",
    "stop that please",
    "shut up",
    "be quiet",
    "go away",
    "you're so annoying",
    "that's wrong",
    "this is broken",
    "it's not working",
    "it doesn't work",
    "I hate this",
    "you are too loud",
])
def test_sentiment_complaints(text):
    assert classify_turn_sentiment(text) == "user_complaint"


@pytest.mark.parametrize("text", [
    "hello robot",
    "what time is it",
    "tell me about the weather",
    "",
    "can you stop by the kitchen",   # 'stop' alone is a command, not a complaint
    "turn the lights off",
])
def test_sentiment_neutral(text):
    assert classify_turn_sentiment(text) is None


def test_sentiment_complaint_wins_mixed_text():
    # Sarcasm-ish mixed signals lean negative by design.
    assert classify_turn_sentiment("great, now it's broken") == "user_complaint"


def test_sentiment_is_case_insensitive():
    assert classify_turn_sentiment("THANK YOU") == "user_compliment"
    assert classify_turn_sentiment("Bad Robot!") == "user_complaint"


def test_sentiment_respects_word_boundaries():
    # 'wrong' inside another word must not trigger.
    assert classify_turn_sentiment("the wrongful-conviction podcast") is None


def test_record_user_turn_neutral_fires_only_user_speaks(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.expression import mood_state as ms
    fired: list[str] = []
    monkeypatch.setattr(ms, "record_event", lambda kind: fired.append(kind))
    assert ms.record_user_turn("hello there") == ["user_speaks"]
    assert fired == ["user_speaks"]


def test_record_user_turn_compliment_layers_sentiment_event(monkeypatch):
    from reachy_subconscious_expression_app.expression import mood_state as ms
    fired: list[str] = []
    monkeypatch.setattr(ms, "record_event", lambda kind: fired.append(kind))
    assert ms.record_user_turn("good robot") == ["user_speaks", "user_compliment"]
    assert fired == ["user_speaks", "user_compliment"]


def test_record_user_turn_complaint_moves_valence_down(tmp_path, monkeypatch):
    """End-to-end through the real singleton: a complaint turn lowers valence
    versus a plain turn (which is valence-neutral)."""
    from reachy_subconscious_expression_app.expression import mood_state as ms
    fresh = MoodState(state_path=tmp_path / "m.json", clock=FakeClock())
    monkeypatch.setattr(ms, "_DEFAULT", fresh)
    before = fresh.snapshot()
    ms.record_user_turn("this is broken and you are annoying")
    after = fresh.snapshot()
    assert after.valence < before.valence
    assert after.engagement > before.engagement  # presence still counts
