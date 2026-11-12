"""E2E for the read-only JSON API surface that the 12-tab screenshot smoke
does NOT exercise. Goal: every served read endpoint gets at least one
behavioural e2e assertion (structure/keys, not brittle exact values).

Covered here:
  - GET /primitives                       (PrimitiveCatalogResponse shape)
  - GET /primitives/by_mood/<category>    (filtered shape for a real category)
  - GET /state                            (aggregated StateResponse top-level keys)
  - GET /transcript                       (TranscriptResponse shape; may be empty)
  - GET /health                           (healthy marker)

These ride the same uvicorn stack via Playwright's APIRequestContext
(`page.request.get`) so the responses come through the real ASGI app exactly
as a browser would see them.
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest


def _has_playwright_browser() -> bool:
    try:
        import playwright  # noqa: F401
    except ImportError:
        return False
    cache = Path.home() / ".cache" / "ms-playwright"
    if not cache.exists():
        return False
    return any(p.name.startswith("chromium") for p in cache.iterdir())


pytestmark = pytest.mark.skipif(
    not _has_playwright_browser(),
    reason="playwright + chromium headless-shell not installed",
)


# ---- GET /health --------------------------------------------------------


def test_health_returns_healthy_marker(live_server, page):
    resp = page.request.get(f"{live_server}/health")
    assert resp.status == 200, resp.text()
    body = resp.json()
    # The route returns {"ok": True, "ts": <float>}.
    assert body.get("ok") is True
    assert isinstance(body.get("ts"), (int, float))
    assert body["ts"] > 0


# ---- GET /primitives ----------------------------------------------------


def test_primitives_catalog_shape(live_server, page, monkeypatch):
    from reachy_subconscious_expression_app.expression import primitives

    dance = SimpleNamespace(name="simple_nod", description="A small nod")
    emotion = SimpleNamespace(name="welcoming1", description="A greeting")
    registry = SimpleNamespace(dances=lambda: {dance.name: dance},
                               emotions=lambda: {emotion.name: emotion})
    monkeypatch.setattr(primitives, "default_registry", lambda: registry)
    resp = page.request.get(f"{live_server}/primitives")
    assert resp.status == 200, resp.text()
    body = resp.json()

    # Top-level keys per PrimitiveCatalogResponse.
    for key in ("counts", "mood_categories", "dances", "emotions"):
        assert key in body, f"missing top-level key {key!r}"

    counts = body["counts"]
    for key in ("dances", "emotions", "mood_categories"):
        assert isinstance(counts[key], int), f"counts.{key} not an int"

    # Non-empty catalog: there is real content vocabulary behind this.
    assert isinstance(body["dances"], list) and body["dances"], "no dances"
    assert isinstance(body["emotions"], list) and body["emotions"], "no emotions"
    assert isinstance(body["mood_categories"], list) and body["mood_categories"], \
        "no mood categories"

    # counts must agree with the list lengths (contract, not a fixed number).
    assert counts["dances"] == len(body["dances"])
    assert counts["emotions"] == len(body["emotions"])
    assert counts["mood_categories"] == len(body["mood_categories"])

    # Each primitive entry has the documented per-entry shape.
    sample = body["dances"][0]
    assert "name" in sample and isinstance(sample["name"], str) and sample["name"]
    assert "description" in sample and isinstance(sample["description"], str)
    # mood_category is str-or-null (key always present, never omitted).
    assert "mood_category" in sample
    assert sample["mood_category"] is None or isinstance(sample["mood_category"], str)


# ---- GET /primitives/by_mood/<category> ---------------------------------


def test_primitives_by_mood_filtered_shape(live_server, page):
    # Discover a valid category from the live catalog rather than hard-coding.
    cat_resp = page.request.get(f"{live_server}/primitives")
    assert cat_resp.status == 200, cat_resp.text()
    categories = cat_resp.json()["mood_categories"]
    assert categories, "expected at least one mood category to test against"
    category = categories[0]

    resp = page.request.get(f"{live_server}/primitives/by_mood/{category}")
    assert resp.status == 200, resp.text()
    body = resp.json()

    # Shape per PrimitiveByMoodResponse.
    assert body.get("mood_category") == category
    assert isinstance(body.get("count"), int)
    assert isinstance(body.get("primitives"), list)
    assert body["count"] == len(body["primitives"])

    # If there are any primitives in this category, they carry kind+name+desc
    # and the kind is one of the documented values.
    for entry in body["primitives"]:
        assert isinstance(entry["name"], str) and entry["name"]
        assert entry["kind"] in ("dance", "emotion"), entry["kind"]
        assert isinstance(entry["description"], str)


def test_primitives_by_mood_unknown_category_404(live_server, page):
    # Unknown category → 404 with the valid-category list so a client can
    # self-correct (documented behaviour, worth pinning).
    resp = page.request.get(
        f"{live_server}/primitives/by_mood/__definitely_not_a_mood__"
    )
    assert resp.status == 404, resp.text()
    body = resp.json()
    assert body.get("ok") is False
    assert "valid" in body.get("error", "")


# ---- GET /state ---------------------------------------------------------


def test_state_aggregator_top_level_keys(live_server, page):
    resp = page.request.get(f"{live_server}/state")
    assert resp.status == 200, resp.text()
    body = resp.json()

    # StateResponse top-level keys are contractually ALWAYS present (sub-block
    # isolation turns a broken helper into a null field, never a 500 or a
    # dropped key). Assert the full documented key set is present.
    expected_keys = {
        "ts",
        "subconscious",
        "conscious",
        "guardian",
        "mood",
        "queue",
        "quiet_mode",
        "intro_pool_mode",
        "current_persona",
        "current_voice_engine",
        "current_model_id",
        "ambient_noise",
        "auto_quiet_history",
        "conv_backend",
        "transcript",
        "voice_path",
    }
    missing = expected_keys - set(body)
    assert not missing, f"missing top-level /state keys: {missing}"

    # ts is an ISO-8601 timestamp string.
    assert isinstance(body["ts"], str) and body["ts"]
    # The two list-typed blocks default to [] (never null) per the contract.
    assert isinstance(body["auto_quiet_history"], list)
    assert isinstance(body["transcript"], list)


# ---- GET /transcript ----------------------------------------------------


def test_transcript_feed_shape(live_server, page):
    resp = page.request.get(f"{live_server}/transcript")
    assert resp.status == 200, resp.text()
    body = resp.json()

    # TranscriptResponse shape: structure, not content (the feed is legitimately
    # empty in a headless test run with no live conversation pipeline).
    assert "model_id" in body  # str-or-null, key always present
    assert body["model_id"] is None or isinstance(body["model_id"], str)
    assert isinstance(body.get("count"), int)
    assert isinstance(body.get("events"), list)
    assert body["count"] == len(body["events"])


def test_transcript_feed_limit_query_is_honoured(live_server, page):
    # The limit query param caps the returned event count. With an empty feed
    # this still must hold (0 <= 0); the assertion is a real invariant either
    # way and exercises the query-param plumbing.
    resp = page.request.get(f"{live_server}/transcript?limit=3")
    assert resp.status == 200, resp.text()
    body = resp.json()
    assert isinstance(body["events"], list)
    assert len(body["events"]) <= 3
    assert body["count"] == len(body["events"])
