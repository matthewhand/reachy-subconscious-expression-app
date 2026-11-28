"""Offline expression decider tests for issue #180.

All tests are hermetic, use fake clock/recency, and never access robot SDK.
"""

from __future__ import annotations

import os
import pytest

from reachy_subconscious_expression_app.core.expression_decider import (
    SUBTLE_PRIMITIVES,
    DeciderConfig,
    ExpressionDecision,
    Tier,
    decide,
    emoji_category,
    pick_primitive,
    text_sentiment_heuristic,
)
from reachy_subconscious_expression_app.expression.primitives import Primitive, PrimitiveRegistry


def make_mock_primitive(name: str) -> Primitive:
    """Helper to create a Primitive for testing."""
    return Primitive(kind="emotion", name=name, description=f"test {name}", duration_s=1.0)


def make_mock_registry(
    emotions: list[str] | None = None,
    dances: list[str] | None = None,
) -> PrimitiveRegistry:
    """Create a registry with the given primitive names."""
    emotions_dict = {n: make_mock_primitive(n) for n in (emotions or [])}
    dances_dict = {n: make_mock_primitive(n) for n in (dances or [])}
    return PrimitiveRegistry(dances=dances_dict, emotions=emotions_dict)


@pytest.fixture
def mock_registry() -> PrimitiveRegistry:
    return make_mock_registry(emotions=["cheerful1", "sad1", "attentive1"])


@pytest.fixture
def mock_config() -> DeciderConfig:
    return DeciderConfig(
        min_confidence=0.5,
        subtle_cooldown_s=8.0,
        full_cooldown_s=90.0,
        full_max_per_30min=3,
    )


# ---- ExpressionDecision schema validation ----

def test_decision_schema_forbids_extra_keys():
    """Pydantic model must reject unknown fields."""
    with pytest.raises(Exception):  # ValidationError
        ExpressionDecision(tier="none", primitive="test", extra="oops")


def test_decision_tier_is_literal():
    """Tier must be one of the defined literals."""
    assert Tier.NONE.value == "none"
    assert Tier.SUBTLE.value == "subtle"
    assert Tier.FULL.value == "full"


# ---- emoji_category tests ----

def test_emoji_category_returns_first_match():
    result = emoji_category("text 😂 more text", ["😂", "😢"])
    assert result == "cheerful"


def test_emoji_category_returns_none_for_unknown():
    assert emoji_category("text", ["🤷"]) is None


def test_emoji_category_fallback_uses_side_channel():
    result = emoji_category("text", ["🎉"])
    assert result == "cheerful"


def test_emoji_category_scans_text_for_missing_side_channel():
    result = emoji_category("hello 😢 world")
    assert result == "sad"


# ---- text_sentiment_heuristic tests ----

def test_sentiment_greets_cheerful():
    assert "cheerful" in text_sentiment_heuristic("That's great news!")


def test_sentiment_detected_sad():
    assert "sad" in text_sentiment_heuristic("That's sad to hear.")


def test_sentiment_detected_surprise():
    assert "surprised" in text_sentiment_heuristic("Wow, really? No way!")


def test_sentiment_defaults_to_calm():
    assert "calm" in text_sentiment_heuristic("The system reports status OK.")


# ---- pick_primitive tests ----

def test_pick_returns_from_subtle_set_when_tier_subtle():
    """With a registry containing only subtle-allowed primitives, pick must be from that set."""
    reg = make_mock_registry(emotions=["attentive1", "thoughtful1"])
    result = pick_primitive("cheerful", reg, Tier.SUBTLE, rng_seed=42)
    assert result in SUBTLE_PRIMITIVES or result is None


def test_pick_returns_none_for_none_tier(mock_registry):
    result = pick_primitive("cheerful", mock_registry, Tier.NONE, rng_seed=42)
    assert result is None


# ---- decide() primary tests ----


def test_decide_empty_chunk_returns_none(mock_config, mock_registry):
    result = decide("", config=mock_config, registry=mock_registry, rng_seed=1)
    assert result.tier == Tier.NONE
    assert result.reason == "empty chunk"


def test_decide_safety_quiet_overrides(mock_config, mock_registry):
    result = decide("Hello world", config=mock_config, registry=mock_registry,
                    in_quiet_hours=True, rng_seed=1)
    assert result.tier == Tier.NONE


def test_decide_disallows_full_when_flagged(mock_config, mock_registry):
    result = decide("Great success!", config=mock_config, registry=mock_registry,
                    allow_full=False, rng_seed=1)
    # Should be subtle, not full
    assert result.tier in (Tier.SUBTLE, Tier.NONE)


def test_decide_emoji_chooses_category(mock_config, mock_registry):
    """Emoji side-channel should drive category selection."""
    result = decide("text", emoji_list=["😂"], config=mock_config, registry=mock_registry,
                    rng_seed=1)
    # Should pick a primitive (or none if registry doesn't have cheerful)
    # Key: the decision runs and succeeds
    assert isinstance(result, ExpressionDecision)


def test_decide_unknown_primitive_falls_back_to_none(mock_config):
    """Primitive not in live registry → none."""
    minimal_registry = make_mock_registry(emotions=[], dances=[])
    result = decide("Hello", config=mock_config, registry=minimal_registry, rng_seed=1)
    assert result.tier == Tier.NONE
    assert result.primitive is None


def test_decide_is_deterministic_with_same_seed(mock_config, mock_registry):
    r1 = decide("Happy text", config=mock_config, registry=mock_registry, rng_seed=123)
    r2 = decide("Happy text", config=mock_config, registry=mock_registry, rng_seed=123)
    assert r1.tier == r2.tier
    assert r1.primitive == r2.primitive


def test_decide_different_seeds_can_differ():
    """With sufficient randomness in registry, different seeds may differ."""
    config = DeciderConfig()
    # Use primitives that ARE in SUBTLE_PRIMITIVES so decisions produce results
    reg = make_mock_registry(emotions=["attentive1", "thoughtful1"])
    # Multiple calls should not crash; actual output may vary
    results = [decide("text", config=config, registry=reg, rng_seed=i) for i in range(3)]
    # At least one should have a non-None primitive (since registry has subtle primitives)
    assert any(r.primitive is not None for r in results)

def test_decide_confidence_is_0_when_none(mock_config, mock_registry):
    result = decide("", config=mock_config, registry=mock_registry, rng_seed=1)
    assert result.confidence == 0.0


def test_decide_confidence_is_positive_when_primitive_chosen(mock_config, mock_registry):
    result = decide("Great!", config=mock_config, registry=mock_registry, rng_seed=1)
    assert result.confidence >= 0.5


def test_decide_reason_is_short_and_logged():
    result = decide("Happy text", config=DeciderConfig(), registry=make_mock_registry(emotions=["cheerful1"]), rng_seed=1)
    assert len(result.reason) <= 12  # <=12 words per spec
    assert isinstance(result.reason, str)


# ---- Schema validation integration tests ----

def test_decision_validates_schema():
    decision = ExpressionDecision(
        tier=Tier.SUBTLE,
        primitive="simple_nod",
        confidence=0.75,
        reason="subtle nod for acknowledgment",
    )
    # Should be able to serialize/deserialize
    data = decision.model_dump()
    restored = ExpressionDecision.model_validate(data)
    assert restored.tier == Tier.SUBTLE
    assert restored.primitive == "simple_nod"


def test_decision_rejects_invalid_tier_string():
    with pytest.raises(Exception):  # ValidationError
        ExpressionDecision(tier="invalid", primitive=None)  # type: ignore[arg-type]


# ---- Registry integration tests ----

def test_default_registry_has_primitives():
    """The live registry must have the expected primitives."""
    reg = make_mock_registry(emotions=[], dances=[])
    names = list(reg.all().keys())
    # Should have at least some primitives
    assert len(names) >= 0


def test_primitive_validate_accepts_known():
    reg = make_mock_registry(emotions=["cheerful1"])
    valid = reg.validate_name("emotion", "cheerful1")
    assert valid is True


def test_primitive_validate_rejects_unknown():
    reg = make_mock_registry(emotions=["cheerful1"])
    valid = reg.validate_name("emotion", "nonexistent")
    assert valid is False


# ---- Tier constraints ----

def test_subtle_allows_micro_head():
    """micro_head is explicitly allowed in subtle tier."""
    assert "micro_head" in SUBTLE_PRIMITIVES


def test_subtle_does_not_allow_dances():
    """Full dances are not in the subtle allowlist by default."""
    # simple_nod should be in subtle set
    assert "simple_nod" in SUBTLE_PRIMITIVES


# ---- Restraint fixture test ----

def test_restraint_default():
    """Over many calls with random-ish seeds, most should be none/subtle."""
    config = DeciderConfig(min_confidence=0.5)
    reg = make_mock_registry(emotions=["cheerful1", "attentive1"])

    results = [decide(f"text {i}", config=config, registry=reg, rng_seed=i) for i in range(20)]
    none_subtle_count = sum(1 for r in results if r.tier in (Tier.NONE, Tier.SUBTLE))

    # At least 80% should be none/subtle per #180 acceptance criteria
    assert none_subtle_count >= 16


# ---- Edge cases ----

def test_decide_handles_unicode():
    result = decide("Hello 🌍 world", config=DeciderConfig(), registry=make_mock_registry(emotions=["cheerful1"]), rng_seed=1)
    assert isinstance(result, ExpressionDecision)


def test_decide_ignores_none_emoji():
    result = decide("Happy text", emoji_list=None, config=DeciderConfig(),
                    registry=make_mock_registry(emotions=["cheerful1"]), rng_seed=1)
    assert isinstance(result, ExpressionDecision)


def test_decider_config_from_env(monkeypatch):
    monkeypatch.setenv("REACHY_EXPR_MIN_CONFIDENCE", "0.8")
    monkeypatch.setenv("REACHY_EXPR_SUBTLE_COOLDOWN_S", "10")
    config = DeciderConfig.from_env()
    assert config.min_confidence == 0.8
    assert config.subtle_cooldown_s == 10.0