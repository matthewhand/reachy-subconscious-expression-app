"""Contract tests for M49.5 — GET /primitives + GET /primitives/by_mood/{category}.

The endpoints expose the live dance + emotion catalog (M4) and the 12 M27
mood categories so external clients (HA automation authors, agents, the
future /express family) don't have to hard-code names or scrape HTML to
learn what's available.

Tests run against the live registry when the dance + emotion libraries are
installed; they skip gracefully on hosts where the libraries aren't there
(CI etc.) — same pattern as test_primitives.py.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.expression.primitive_tags import CATEGORIES, TAGS
from reachy_subconscious_expression_app.expression.primitives import default_registry
from reachy_subconscious_expression_app.webui import server


EXPECTED_DANCES = 20
EXPECTED_EMOTIONS = 85
EXPECTED_CATEGORIES = 12


@pytest.fixture
def client() -> TestClient:
    return TestClient(server.app)


def _registry_loaded() -> bool:
    """True iff the live dance + emotion libraries populated the registry."""
    reg = default_registry()
    try:
        return bool(reg.dances()) and bool(reg.emotions())
    except Exception:
        return False


# ---- GET /primitives ------------------------------------------------------

def test_primitives_catalog_returns_200(client):
    r = client.get("/primitives")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/json")


def test_primitives_catalog_has_top_level_shape(client):
    r = client.get("/primitives")
    body = r.json()
    assert set(body.keys()) >= {"counts", "mood_categories", "dances", "emotions", "audio_filter"}
    assert set(body["counts"].keys()) >= {"dances", "emotions", "mood_categories"}


def test_primitives_catalog_documents_audio_fields(client):
    spec = client.get("/openapi.json").json()
    schemas = spec["components"]["schemas"]
    response = schemas["PrimitiveCatalogResponse"]["properties"]
    entry = schemas["PrimitiveCatalogEntry"]["properties"]
    assert set(response["audio_filter"]["enum"]) == {"all", "silent", "sound"}
    for field in ("has_sound", "sound_allowed", "plays_sound"):
        assert entry[field]["type"] == "boolean"


def test_primitives_catalog_counts_match_registry(client):
    """Counts must match the registry exactly — 20 dances / 85 emotions / 12 moods."""
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives")
    body = r.json()
    assert body["counts"]["dances"] == EXPECTED_DANCES, body["counts"]
    assert body["counts"]["emotions"] == EXPECTED_EMOTIONS, body["counts"]
    assert body["counts"]["mood_categories"] == EXPECTED_CATEGORIES
    # And the list lengths agree with the counts:
    assert len(body["dances"]) == body["counts"]["dances"]
    assert len(body["emotions"]) == body["counts"]["emotions"]
    assert len(body["mood_categories"]) == body["counts"]["mood_categories"]


def test_mood_categories_match_m4_spec(client):
    """The 12 mood categories from the M4/M27 spec, in the documented order."""
    r = client.get("/primitives")
    body = r.json()
    assert body["mood_categories"] == list(CATEGORIES)
    assert len(body["mood_categories"]) == EXPECTED_CATEGORIES


def test_each_dance_has_the_three_documented_fields(client):
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives")
    body = r.json()
    assert body["dances"], "expected at least one dance"
    for entry in body["dances"]:
        assert set(entry.keys()) >= {"name", "description", "mood_category"}
        assert isinstance(entry["name"], str) and entry["name"]
        assert isinstance(entry["description"], str)  # may be ""
        # mood_category is either a string from CATEGORIES or null
        cat = entry["mood_category"]
        if cat is not None:
            assert cat in CATEGORIES


def test_each_emotion_has_the_three_documented_fields(client):
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives")
    body = r.json()
    assert body["emotions"], "expected at least one emotion"
    for entry in body["emotions"]:
        assert set(entry.keys()) >= {"name", "description", "mood_category"}
        assert isinstance(entry["name"], str) and entry["name"]
        assert isinstance(entry["description"], str)  # may be ""
        cat = entry["mood_category"]
        if cat is not None:
            assert cat in CATEGORIES


def test_primitives_are_sorted_by_name(client):
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives")
    body = r.json()
    dance_names = [d["name"] for d in body["dances"]]
    emo_names = [e["name"] for e in body["emotions"]]
    assert dance_names == sorted(dance_names)
    assert emo_names == sorted(emo_names)


def test_known_primitives_present_with_tag(client):
    """Spot-check a couple of well-known primitives + their tagged mood."""
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives")
    body = r.json()
    by_name = {d["name"]: d for d in body["dances"]} | {
        e["name"]: e for e in body["emotions"]
    }
    # simple_nod is tagged ["calm", "love"] in the M27 TAGS table — primary == "calm".
    assert "simple_nod" in by_name
    assert by_name["simple_nod"]["mood_category"] == "calm"
    # welcoming1 is tagged ["love", "joy"] — primary == "love".
    assert "welcoming1" in by_name
    assert by_name["welcoming1"]["mood_category"] == "love"


# ---- GET /primitives/by_mood/{category} ----------------------------------

def test_by_mood_joy_returns_200(client):
    r = client.get("/primitives/by_mood/joy")
    assert r.status_code == 200, r.text


def test_by_mood_joy_returns_only_joy_tagged_primitives(client):
    if not _registry_loaded():
        pytest.skip("dance + emotion libraries not loadable on this host")
    r = client.get("/primitives/by_mood/joy")
    body = r.json()
    assert body["mood_category"] == "joy"
    assert body["count"] == len(body["primitives"])
    assert body["count"] > 0, "expected at least one joy-tagged primitive"
    for entry in body["primitives"]:
        assert set(entry.keys()) == {"name", "kind", "description"}
        assert entry["kind"] in {"dance", "emotion"}
        # The primitive must be tagged "joy" in the M27 TAGS table.
        assert "joy" in TAGS.get(entry["name"], []), (
            f"{entry['name']} returned for /by_mood/joy but not tagged 'joy'"
        )


def test_by_mood_unknown_category_returns_404(client):
    r = client.get("/primitives/by_mood/nonexistent")
    assert r.status_code == 404
    body = r.json()
    assert body["ok"] is False
    assert "nonexistent" in body["error"]
    # Helpful error must include the list of valid categories.
    for cat in CATEGORIES:
        assert cat in body["error"], f"missing {cat!r} in error: {body['error']}"


@pytest.mark.parametrize("category", list(CATEGORIES))
def test_by_mood_works_for_every_documented_category(client, category):
    r = client.get(f"/primitives/by_mood/{category}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["mood_category"] == category
    assert isinstance(body["count"], int)
    assert body["count"] == len(body["primitives"])
