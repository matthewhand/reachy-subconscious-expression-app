"""Contract tests for M4 — PrimitiveRegistry + intent mapping."""

from __future__ import annotations

import random
from typing import Iterable

import pytest

from reachy_subconscious_expression_app.expression.primitives import (
    INTENT_TO_PRIMITIVES,
    Primitive,
    PrimitiveRegistry,
    ULTIMATE_FALLBACK,
    default_registry,
)


def _mock_registry(dances: Iterable[str] = (), emotions: Iterable[str] = ()) -> PrimitiveRegistry:
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, f"desc {n}", 3.0) for n in dances},
        emotions={n: Primitive("emotion", n, f"desc {n}", 2.0) for n in emotions},
    )


# ---- listing / validation -------------------------------------------------

def test_validate_name_dance():
    r = _mock_registry(dances=["simple_nod"], emotions=["welcoming1"])
    assert r.validate_name("dance", "simple_nod") is True
    assert r.validate_name("dance", "welcoming1") is False  # wrong kind
    assert r.validate_name("dance", "not_real") is False


def test_validate_name_emotion():
    r = _mock_registry(dances=["simple_nod"], emotions=["welcoming1"])
    assert r.validate_name("emotion", "welcoming1") is True
    assert r.validate_name("emotion", "simple_nod") is False


def test_validate_name_invalid_kind_returns_false():
    r = _mock_registry(emotions=["welcoming1"])
    assert r.validate_name("nonsense", "welcoming1") is False  # type: ignore[arg-type]


def test_list_payloads_are_sorted():
    r = _mock_registry(dances=["z_dance", "a_dance"], emotions=["zeal1", "amazed1"])
    dances = r.list_dances_payload()
    emos = r.list_emotions_payload()
    assert [d["name"] for d in dances] == ["a_dance", "z_dance"]
    assert [e["name"] for e in emos] == ["amazed1", "zeal1"]
    # Each entry has both fields
    for entry in dances + emos:
        assert "name" in entry and "description" in entry


def test_get_returns_either_kind():
    r = _mock_registry(dances=["simple_nod"], emotions=["welcoming1"])
    assert r.get("simple_nod").kind == "dance"
    assert r.get("welcoming1").kind == "emotion"
    assert r.get("nope") is None


def test_all_includes_both_kinds():
    r = _mock_registry(dances=["d1"], emotions=["e1"])
    assert set(r.all()) == {"d1", "e1"}


# ---- pick_for_intent ------------------------------------------------------

def test_pick_returns_name_from_registry_for_known_intent():
    """All rule-table picks must be names actually in the registry."""
    # Provide everything the rule table mentions.
    all_table_names = set()
    for names in INTENT_TO_PRIMITIVES.values():
        all_table_names.update(names)
    r = _mock_registry(dances=all_table_names, emotions=set())  # all as dances
    for intent_key, _ in INTENT_TO_PRIMITIVES.keys():
        pick = r.pick_for_intent(intent_key)
        assert pick in all_table_names, f"intent {intent_key!r} picked {pick!r} not in table"


def test_pick_prefers_prosody_specific_match():
    r = _mock_registry(emotions=["welcoming1", "welcoming2", "enthusiastic1", "helpful1"])
    # ("greet", "energetic") -> ["welcoming1", "enthusiastic1"]
    rng = random.Random(0)
    pick = r.pick_for_intent("greet", "energetic", rng=rng)
    assert pick in {"welcoming1", "enthusiastic1"}


def test_pick_falls_back_to_intent_only_when_prosody_unknown():
    r = _mock_registry(emotions=["welcoming1", "welcoming2", "helpful1"])
    # No (greet, "blizzard") in table, but (greet, None) is welcoming1/welcoming2/helpful1
    pick = r.pick_for_intent("greet", "blizzard")  # type: ignore[arg-type]
    assert pick in {"welcoming1", "welcoming2", "helpful1"}


def test_pick_skips_candidates_missing_from_registry():
    # Only one of the calm candidates is present.
    r = _mock_registry(emotions=["serenity1"])
    pick = r.pick_for_intent("calm")
    assert pick == "serenity1"


def test_pick_falls_back_to_ultimate_when_no_rule_match():
    """An unknown intent + only the ultimate-fallback present → returns it."""
    r = _mock_registry(dances=[ULTIMATE_FALLBACK])
    pick = r.pick_for_intent("unknown_intent")  # type: ignore[arg-type]
    assert pick == ULTIMATE_FALLBACK


def test_pick_uses_intent_as_literal_name_if_present():
    """If a primitive happens to be named the intent (e.g. 'curious1' vs 'curious')."""
    r = _mock_registry(emotions=["curious"])  # literal match
    pick = r.pick_for_intent("curious")
    assert pick == "curious"


def test_pick_raises_when_registry_empty():
    r = _mock_registry()
    with pytest.raises(RuntimeError):
        r.pick_for_intent("amused")


def test_pick_random_picks_vary_with_rng():
    r = _mock_registry(emotions=["welcoming1", "welcoming2", "helpful1"])
    picks = {r.pick_for_intent("greet", rng=random.Random(seed)) for seed in range(50)}
    # With 3 candidates and 50 seeds, we expect more than 1 unique pick.
    assert len(picks) > 1


# ---- live registry sanity (requires installed reachy libs) ---------------

def test_default_registry_loads_real_libraries():
    """Smoke test that the actual installed libraries populate the registry.

    Skips gracefully on systems without the libs (CI etc.)."""
    r = default_registry()
    try:
        dances = r.dances()
        emos = r.emotions()
    except Exception as e:
        pytest.skip(f"live libraries not loadable: {e}")
    if not dances or not emos:
        pytest.skip("registries empty — libraries missing on this host")
    # Known names from M1.5 should be there.
    assert "simple_nod" in dances
    assert "welcoming1" in emos
    # Every rule-table candidate that exists should be valid:
    for cands in INTENT_TO_PRIMITIVES.values():
        for c in cands:
            if c in dances:
                assert r.validate_name("dance", c)
            if c in emos:
                assert r.validate_name("emotion", c)
