"""M27 v2 — live mood state contract tests."""

from __future__ import annotations

import time

import pytest

from reachy_subconscious_expression_app.mood_state import (
    BASELINE,
    MOOD_DELTAS,
    MoodState,
    record_event,
)
from reachy_subconscious_expression_app.primitive_tags import MoodAxes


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
    from reachy_subconscious_expression_app import mood_state as ms
    # Force a fresh default so prior test state doesn't bleed in
    monkeypatch.setattr(ms, "_DEFAULT", None)
    assert record_event("not_a_real_event_kind") is None


def test_default_state_singleton():
    from reachy_subconscious_expression_app.mood_state import default_state
    a = default_state()
    b = default_state()
    assert a is b


def test_record_event_actually_applies_mood_delta(tmp_path, monkeypatch):
    """End-to-end: record_event('milestone_done') should boost valence + engagement."""
    from reachy_subconscious_expression_app import mood_state as ms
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
    from reachy_subconscious_expression_app import mood_state as ms
    fresh = MoodState(state_path=tmp_path / "m.json")
    monkeypatch.setattr(ms, "_DEFAULT", fresh)
    for kind in MOOD_DELTAS:
        result = ms.record_event(kind)
        assert result is not None, f"record_event({kind!r}) returned None"
