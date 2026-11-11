"""Contract tests for the /express/* family (M49 phase-1 deferred item).

The WebUI stays a sidecar: every route here must ONLY enqueue a
MotionDesire (the subconscious motor-owner plays it) — and /express/preview
must enqueue NOTHING.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.core import queue as queue_mod
from reachy_subconscious_expression_app.core.schema import MotionDesire


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def desires_path(tmp_path, monkeypatch):
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    # Seed minimal primitives registry so preview pick + happy POST paths drive real code even without dance libs
    from reachy_subconscious_expression_app.expression import primitives as prim_mod
    seeded = prim_mod.PrimitiveRegistry(
        dances={"nod1": prim_mod.Primitive(kind="dance", name="nod1", description="test", duration_s=1.0)},
        emotions={"thoughtful1": prim_mod.Primitive(kind="emotion", name="thoughtful1", description="test", duration_s=1.0)},
    )
    monkeypatch.setattr(prim_mod, "_default", seeded, raising=False)
    monkeypatch.setattr(prim_mod, "default_registry", lambda: seeded, raising=False)
    return p


def _drained(path):
    return [MotionDesire.model_validate(json.loads(line))
            for line in path.read_text().splitlines() if line.strip()]


def test_express_page_passes_contract(client):
    """Express live page (slim) - contract covered solely by test_live_slug_gates.py.
    Keep only route/API/seeded assertions here."""
    # no duplicate DOM contract call; real POST paths below drive shipped express router
    r = client.get("/express")
    assert r.status_code == 200


def _some_dance(client):
    data = client.get("/primitives").json()
    if data.get("dances"):
        return data["dances"][0]["name"]
    return "nod1"  # fallback for empty registry (drive real when libs present)


def _some_emotion(client):
    data = client.get("/primitives").json()
    if data.get("emotions"):
        return data["emotions"][0]["name"]
    return "thoughtful1"  # fallback for empty registry (drive real when libs present)


# ---- POST /express ---------------------------------------------------------


def test_express_enqueues_registry_pick_desire(client, desires_path):
    r = client.post("/express", json={"intent": "amused", "prosody": "energetic"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["queue_depth"] == 1
    desires = _drained(desires_path)
    assert len(desires) == 1
    d = desires[0]
    assert d.source == "tool_call"
    assert d.intent == "amused"
    assert d.prosody == "energetic"
    assert d.primitives == []          # registry picks at execute time
    assert str(d.id) == body["desire_id"]


def test_express_with_explicit_primitive_and_announce(client, desires_path):
    name = _some_emotion(client)
    r = client.post("/express", json={
        "intent": "alert",
        "primitives": [name],
        "intensity": 0.9,
        "announce_text": "Watch this.",
        "announce_instructions": "dramatic flourish",
    })
    assert r.status_code == 200, r.text
    d = _drained(desires_path)[0]
    assert d.primitives == [name]
    assert d.announce_text == "Watch this."
    assert d.announce_instructions == "dramatic flourish"


def test_express_rejects_unknown_primitive(client, desires_path):
    r = client.post("/express", json={"intent": "alert",
                                      "primitives": ["no_such_move_xyz"]})
    assert r.status_code == 400
    assert "no_such_move_xyz" in r.json()["error"]
    assert "/primitives" in r.json()["hint"]
    if desires_path.exists():
        assert desires_path.read_text() == ""


def test_express_accepts_posture_markers(client, desires_path):
    r = client.post("/express", json={"intent": "calm",
                                      "primitives": ["neutral_pose"]})
    assert r.status_code == 200, r.text
    assert _drained(desires_path)[0].primitives == ["neutral_pose"]


def test_express_rejects_unknown_intent(client, desires_path):
    r = client.post("/express", json={"intent": "explode"})
    assert r.status_code == 422  # pydantic literal validation


def test_express_rejects_extra_fields(client, desires_path):
    r = client.post("/express", json={"intent": "calm", "motor_speed": 99})
    assert r.status_code == 422


def test_express_clamps_are_schema_bounds(client, desires_path):
    r = client.post("/express", json={"intent": "calm", "intensity": 1.5})
    assert r.status_code == 422
    r = client.post("/express", json={"intent": "calm", "duration_hint_s": 60})
    assert r.status_code == 422


# ---- POST /express/dance/{name} + /express/emotion/{name} -------------------


def test_express_dance_by_name(client, desires_path):
    name = _some_dance(client)
    r = client.post(f"/express/dance/{name}")
    assert r.status_code == 200, r.text
    assert r.json()["primitives"] == [name]
    d = _drained(desires_path)[0]
    assert d.primitives == [name]
    assert d.source == "tool_call"


def test_express_dance_unknown_404s_with_hint(client, desires_path):
    r = client.post("/express/dance/the_macarena")
    assert r.status_code == 404
    assert "the_macarena" in r.json()["error"]
    assert "/primitives" in r.json()["hint"]


def test_express_emotion_by_name_with_overrides(client, desires_path):
    name = _some_emotion(client)
    r = client.post(f"/express/emotion/{name}", json={
        "intensity": 0.8, "prosody": "warm", "announce_text": "Aww.",
    })
    assert r.status_code == 200, r.text
    d = _drained(desires_path)[0]
    assert d.primitives == [name]
    assert d.intensity == 0.8
    assert d.prosody == "warm"
    assert d.announce_text == "Aww."


def test_express_emotion_rejects_dance_name(client, desires_path):
    """The two by-name routes are kind-scoped: a dance name on the emotion
    route is a 404, not a silent cross-kind play."""
    name = _some_dance(client)
    r = client.post(f"/express/emotion/{name}")
    assert r.status_code == 404


def test_express_dance_bad_override_body_422s(client, desires_path):
    name = _some_dance(client)
    r = client.post(f"/express/dance/{name}", json={"intensity": 5.0})
    assert r.status_code == 422


# ---- POST /express/preview ---------------------------------------------------


def test_preview_resolves_explicit_primitive_and_enqueues_nothing(client, desires_path):
    name = _some_dance(client)
    r = client.post("/express/preview", json={"intent": "amused",
                                              "primitives": [name]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["would_enqueue"] is False
    assert body["primitive"] == name
    assert body["kind"] == "dance"
    assert "frames" in body
    assert isinstance(body["frames"], list)
    # Seeded registry name is not a live DanceMove — frames may be empty.
    # The whole point of preview: the queue is untouched.
    if desires_path.exists():
        assert desires_path.read_text() == ""


def test_preview_resolves_registry_pick(client, desires_path):
    r = client.post("/express/preview", json={"intent": "greet",
                                              "prosody": "warm"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["primitive"]            # the registry picked something
    assert body["kind"] in ("dance", "emotion")
    if desires_path.exists():
        assert desires_path.read_text() == ""


def test_preview_resolves_announce_instructions(client, desires_path, monkeypatch):
    monkeypatch.delenv("REACHY_TTS_NETWORK_INSTRUCTIONS", raising=False)
    monkeypatch.delenv("REACHY_TTS_PROSODY_INSTRUCTIONS", raising=False)
    r = client.post("/express/preview", json={
        "intent": "alert", "prosody": "serious",
        "announce_instructions": "boom with thunder",
    })
    assert r.json()["announce_instructions_resolved"] == "boom with thunder"
    # and the prosody-derived default when unset
    r = client.post("/express/preview", json={"intent": "alert",
                                              "prosody": "serious"})
    from reachy_subconscious_expression_app.tts.engines import PROSODY_INSTRUCTIONS
    assert r.json()["announce_instructions_resolved"] == PROSODY_INSTRUCTIONS["serious"]


def test_preview_rejects_unknown_primitive(client, desires_path):
    r = client.post("/express/preview", json={"intent": "alert",
                                              "primitives": ["bogus_move"]})
    assert r.status_code == 400


# ---- surface ----------------------------------------------------------------


def test_express_routes_in_openapi_with_expression_tag(client):
    spec = client.get("/openapi.json").json()
    for path in ("/express", "/express/dance/{name}",
                 "/express/emotion/{name}", "/express/preview"):
        assert path in spec["paths"], f"{path} missing from OpenAPI"
        assert spec["paths"][path]["post"]["tags"] == ["expression"]


def test_express_in_landing_categories(client):
    cats = client.get("/api").json()["categories"]
    assert "expression" in cats
    assert "/express" in cats["expression"]


# ---- QA-pass fixes (2026-06-10 M24 review findings) --------------------------


def test_express_rejects_posture_marker_mixed_with_primitives(client, desires_path):
    """The executor's posture special-case fires on membership and drops the
    rest of the list — the API must refuse the combination, not silently
    truncate (M24 finding 2)."""
    name = _some_dance(client)
    r = client.post("/express", json={"intent": "calm",
                                      "primitives": [name, "neutral_pose"]})
    assert r.status_code == 400
    assert "cannot be combined" in r.json()["error"]
    if desires_path.exists():
        assert desires_path.read_text() == ""


def test_express_rejects_posture_marker_with_announce_text(client, desires_path):
    """Posture path returns before TTS — announce_text would be silently
    dropped (M24 finding 2)."""
    r = client.post("/express", json={"intent": "calm",
                                      "primitives": ["stand_up_straight"],
                                      "announce_text": "never spoken"})
    assert r.status_code == 400
    assert "announce_text" in r.json()["error"]


def test_express_queue_depth_comes_from_enqueue_ack(client, desires_path, monkeypatch):
    """queue_depth must be the value computed under the enqueue flock, not a
    second racy depth() read (M24 finding 1)."""
    # desires_path already monkeypatched DesiresQueue to a lambda; recover
    # the genuine class from an instance of it.
    real = type(queue_mod.DesiresQueue())

    class _DrainedBetween(real):
        def depth(self):  # a second read would see a drained (empty) queue
            return 0

    monkeypatch.setattr(queue_mod, "DesiresQueue",
                        lambda: _DrainedBetween(path=desires_path))
    r = client.post("/express", json={"intent": "calm"})
    assert r.status_code == 200
    assert r.json()["queue_depth"] == 1


def test_preview_reports_full_sequence(client, desires_path):
    """The executor plays the WHOLE primitives list in order (M20.13);
    preview must mirror that, not just the head (M24 finding 3)."""
    dances = client.get("/primitives").json()["dances"]
    names = [d["name"] for d in dances[:3]]
    r = client.post("/express/preview", json={"intent": "amused",
                                              "primitives": names})
    assert r.status_code == 200
    body = r.json()
    assert body["sequence"] == names
    assert body["primitive"] == names[0]


def test_preview_registry_pick_sequence_is_single(client, desires_path):
    r = client.post("/express/preview", json={"intent": "greet"})
    body = r.json()
    assert body["sequence"] == [body["primitive"]]


def test_preview_rejects_posture_conflict_like_express(client, desires_path):
    name = _some_emotion(client)
    r = client.post("/express/preview", json={"intent": "calm",
                                              "primitives": ["neutral_pose", name]})
    assert r.status_code == 400
