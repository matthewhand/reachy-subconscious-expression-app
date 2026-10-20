"""M32 — tests for the haystack-backed entity index."""

from __future__ import annotations

import pytest

pytest.importorskip("haystack")

from reachy_subconscious_expression_app.llm.entity_search import (
    EntityIndex,
    search_entities,
)


SAMPLE_ENTITIES = [
    {"entity_id": "light.kitchen_ceiling_main",
     "state": "off",
     "attributes": {"friendly_name": "Kitchen Ceiling"}},
    {"entity_id": "light.kitchen_under_cabinet",
     "state": "off",
     "attributes": {"friendly_name": "Kitchen Under-Cabinet"}},
    {"entity_id": "light.bedroom_main",
     "state": "on",
     "attributes": {"friendly_name": "Bedroom Light"}},
    {"entity_id": "switch.kettle",
     "state": "off",
     "attributes": {"friendly_name": "Kettle"}},
    {"entity_id": "sensor.outdoor_temp",
     "state": "12.4",
     "attributes": {"friendly_name": "Outdoor Temperature",
                    "unit_of_measurement": "°C"}},
    {"entity_id": "media_player.living_room_speaker",
     "state": "idle",
     "attributes": {"friendly_name": "Living Room Speaker"}},
]


@pytest.fixture
def idx():
    i = EntityIndex(ttl_s=999)
    i.rebuild(SAMPLE_ENTITIES)
    return i


def test_index_builds():
    i = EntityIndex()
    assert i.rebuild(SAMPLE_ENTITIES) == 6
    assert i.entity_count == 6


def test_index_skips_entities_without_id():
    i = EntityIndex()
    n = i.rebuild([{"state": "x", "attributes": {}}, *SAMPLE_ENTITIES])
    assert n == 6  # the entity without an id was dropped


def test_search_returns_hits(idx):
    hits = idx.search("kitchen")
    assert hits  # at least one
    names = [h.entity_id for h in hits]
    # Both kitchen lights should rank in the top hits for query "kitchen"
    assert any("kitchen" in n for n in names)


def test_search_top_k_caps_results(idx):
    hits = idx.search("light", top_k=2)
    assert len(hits) <= 2


def test_search_unknown_query_returns_possibly_empty(idx):
    """BM25 may still return results from word overlap; just assert no crash."""
    hits = idx.search("xyzpdq_not_a_real_thing")
    assert isinstance(hits, list)


def test_search_domain_filter_excludes_other_domains(idx):
    """Filter to domain='switch' — only the kettle should come through."""
    hits = idx.search("kettle", domain="switch")
    assert hits
    for h in hits:
        assert h.entity_id.startswith("switch.")


def test_search_returns_friendly_name_and_state(idx):
    hits = idx.search("kitchen ceiling")
    assert hits
    top = hits[0]
    assert top.entity_id  # not empty
    assert top.friendly_name  # not empty
    assert top.state in {"on", "off"}


def test_search_before_build_returns_empty():
    i = EntityIndex()
    assert i.search("anything") == []


def test_index_marks_itself_stale_after_ttl():
    i = EntityIndex(ttl_s=0.001)
    i.rebuild(SAMPLE_ENTITIES[:2])
    import time
    time.sleep(0.01)
    assert i.stale() is True


def test_search_entities_helper_calls_ha_when_stale(monkeypatch):
    """search_entities should refresh the index from HA if stale."""
    from reachy_subconscious_expression_app.llm import entity_search as es
    # Force a fresh module-level index for isolation
    monkeypatch.setattr(es, "_DEFAULT", None)

    calls = {"count": 0}

    def fake_ha_get(path: str):
        calls["count"] += 1
        return {"ok": True, "data": SAMPLE_ENTITIES}

    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_get", fake_ha_get)
    hits = es.search_entities("kitchen", fetch_if_stale=True)
    assert calls["count"] == 1
    assert any("kitchen" in h.entity_id for h in hits)


def test_search_entities_helper_skips_fetch_when_disabled(monkeypatch):
    from reachy_subconscious_expression_app.llm import entity_search as es
    monkeypatch.setattr(es, "_DEFAULT", None)

    def boom(*a, **kw):
        raise RuntimeError("must not call HA")

    monkeypatch.setattr("reachy_subconscious_expression_app.integrations.ha_client.ha_get", boom)
    hits = es.search_entities("anything", fetch_if_stale=False)
    assert hits == []
