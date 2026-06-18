"""Contract tests for M27 — primitive mood-category tagging + pool selection."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.expression import primitive_tags as pt
from reachy_subconscious_expression_app.expression.primitive_tags import (
    CATEGORIES,
    MoodAxes,
    categories_for,
    categories_for_mood,
    pool_for_mood,
    primitives_for,
    primitives_for_any,
)
from reachy_subconscious_expression_app.expression.primitives import default_registry


def test_categories_constant_has_12_entries():
    assert len(CATEGORIES) == 12
    assert "joy" in CATEGORIES and "shy" in CATEGORIES


def test_every_tag_uses_a_known_category():
    for name, cats in pt.TAGS.items():
        for c in cats:
            assert c in CATEGORIES, f"{name!r} has unknown category {c!r}"


def test_categories_for_unknown_returns_empty():
    assert categories_for("not_a_real_primitive") == []


def test_known_emotion_categorisations():
    """A few hand-picked sanity checks. Update if you change the tags."""
    assert "joy" in categories_for("welcoming1")
    assert "sad" in categories_for("sad1")
    assert "angry" in categories_for("furious1")
    assert "calm" in categories_for("serenity1")
    assert "playful" in categories_for("chicken_peck")
    assert "fearful" in categories_for("fear1")


def test_each_category_has_at_least_one_primitive():
    """If a category has no tagged primitive, mood routing would dead-end."""
    for c in CATEGORIES:
        prims = primitives_for(c)
        assert prims, f"category {c!r} has no primitives"


def test_primitives_for_any_unions_without_duplicates():
    a = primitives_for("joy")
    b = primitives_for("love")
    union = primitives_for_any("joy", "love")
    assert len(union) == len(set(union))  # no dups
    assert set(union) == set(a) | set(b)


def test_categories_for_high_valence_high_arousal_is_joy_excited_or_playful():
    cats = categories_for_mood(MoodAxes(valence=0.8, arousal=0.7, engagement=0.9))
    assert any(c in ("joy", "excited", "playful") for c in cats)


def test_categories_for_low_arousal_low_engagement_is_bored_or_sad():
    cats = categories_for_mood(MoodAxes(valence=-0.4, arousal=-0.6, engagement=0.1))
    assert any(c in ("bored", "sad") for c in cats)


def test_categories_for_neutral_returns_calm_or_curious():
    cats = categories_for_mood(MoodAxes(valence=0.0, arousal=0.0, engagement=0.5))
    assert any(c in ("calm", "curious") for c in cats)


def test_pool_for_mood_returns_real_primitive_names():
    pool = pool_for_mood(MoodAxes(valence=0.8, arousal=0.7, engagement=0.9))
    assert pool
    # Each name in pool must be one we've tagged
    for name in pool:
        assert categories_for(name)


def test_registry_pick_for_mood_chooses_a_known_primitive():
    reg = default_registry()
    if not reg.all():
        pytest.skip("live primitive libraries not loaded")
    pick = reg.pick_for_mood(MoodAxes(valence=0.5, arousal=0.5))
    assert pick is not None
    assert pick in reg.all()


def test_registry_by_category_returns_only_tagged_primitives():
    reg = default_registry()
    if not reg.all():
        pytest.skip("live primitive libraries not loaded")
    joys = reg.by_category("joy")
    for p in joys:
        assert "joy" in categories_for(p.name)


def test_tags_cover_all_known_dances():
    """Every dance from the dance library should be tagged (eventually)."""
    reg = default_registry()
    dances = reg.dances()
    if not dances:
        pytest.skip("dance library not loaded")
    untagged = [n for n in dances if not categories_for(n)]
    # We hand-tagged all 20 known dances. New ones might appear over time;
    # this test surfaces them so M24 QA can audit.
    assert not untagged, f"untagged dances: {untagged}"


def test_tags_cover_most_known_emotions():
    """Most emotions should be tagged. New emotions might appear in HF dataset."""
    reg = default_registry()
    emos = reg.emotions()
    if not emos:
        pytest.skip("emotions library not loaded")
    untagged = [n for n in emos if not categories_for(n)]
    # Allow a small drift window for new emotions added to the HF dataset
    # since we wrote the table. Flag for M24 QA.
    assert len(untagged) <= 5, f"too many untagged emotions ({len(untagged)}): {untagged[:10]}"
