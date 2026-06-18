"""M44 — Express tab (operator expression/dance picker) contract tests.

The page is a thin face over contracts that already have their own suites:
the /express/* family (test_express_api.py), the M36 motor-state file
(test_webui.py snapshot cases), and the family auth tier
(test_auth_tiers.py). Here we pin:

- the page renders FAMILY-tier with both catalogs baked in + a testid on
  every control;
- the preview/fire wiring: the exact payload shapes the Alpine component
  sends are accepted by the routes (preview enqueues NOTHING, fire
  enqueues exactly one desire) — same DesiresQueue-redirect convention as
  test_express_api.py, so no test ever touches the live queue;
- the busy indicator renders from a tmp motor-state contract via the same
  /ws/state read path the Signals tab uses;
- the component JS is served;
- the nav entry exists (mirrors how Diary/Motors register: NAV_GROUPS).
"""

from __future__ import annotations

import json
import time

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
    """Redirect every DesiresQueue() the routes construct into tmp — the
    test_express_api.py convention; the live queue is never touched."""
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    return p


def _drained(path):
    return [MotionDesire.model_validate(json.loads(line))
            for line in path.read_text().splitlines() if line.strip()]


def _catalog(client):
    return client.get("/primitives").json()


# ---- page render ------------------------------------------------------------


def test_express_page_renders_with_both_catalogs(client):
    cat = _catalog(client)
    r = client.get("/express")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    # Both catalogs are baked into the page (server-rendered JSON for the
    # Alpine component) — spot-check first + last of each, plus counts.
    for kind in ("dances", "emotions"):
        names = [e["name"] for e in cat[kind]]
        assert names, f"live registry has no {kind}?"
        assert names[0] in r.text
        assert names[-1] in r.text
    assert f"dance ({cat['counts']['dances']})" in r.text
    assert f"emotion ({cat['counts']['emotions']})" in r.text


@pytest.mark.parametrize("testid", [
    "express-kind-select",
    "express-primitive-select",
    "express-prosody-select",
    "express-intensity",
    "express-primitive-description",
    "express-preview-btn",
    "express-fire-btn",
    "express-fire-result",
    "express-preview-result",
    "express-preview-sequence",
    "express-preview-error",
    "express-busy",
])
def test_express_page_has_testid_on_every_control(client, testid):
    r = client.get("/express")
    assert f'data-testid="{testid}"' in r.text, f"{testid} missing"


def test_express_page_in_live_nav(client):
    """Mirrors how Diary/Motors expose themselves: a NAV_GROUPS Live entry
    rendered by base.html on every page."""
    assert ("express", "Express") in dict(server.NAV_GROUPS)["Live"]
    r = client.get("/overview")
    assert 'href="/express"' in r.text
    # And the tab marks itself active on its own page.
    assert 'class="active"' in client.get("/express").text


# ---- preview + fire wiring ---------------------------------------------------
#
# The page's component posts exactly these payload shapes (see
# static/express_picker.js). Pin them against the live routes so a future
# /express schema change can't silently strand the UI.


def test_preview_wiring_payload_shape_resolves_and_enqueues_nothing(
        client, desires_path):
    name = _catalog(client)["dances"][0]["name"]
    r = client.post("/express/preview", json={
        "intent": "acknowledge",      # the component's fixed inert intent
        "prosody": "energetic",
        "primitives": [name],
        "intensity": 0.7,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["would_enqueue"] is False
    assert body["sequence"] == [name]
    assert body["kind"] == "dance"
    # The whole point of preview: queue untouched.
    assert not desires_path.exists() or desires_path.read_text() == ""


def test_fire_wiring_payload_shape_enqueues_one_desire(client, desires_path):
    name = _catalog(client)["emotions"][0]["name"]
    r = client.post(f"/express/emotion/{name}", json={
        "prosody": "warm",            # the component's overrides body
        "intensity": 0.85,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["primitives"] == [name]
    desires = _drained(desires_path)
    assert len(desires) == 1
    assert desires[0].primitives == [name]
    assert desires[0].prosody == "warm"
    assert desires[0].intensity == 0.85


def test_page_wires_preview_fire_and_disable_while_playing(client):
    """The rendered page must call the /express family (not bespoke paths)
    and gate the fire button on the M36 playing state."""
    page = client.get("/express").text
    js = client.get("/static/express_picker.js").text
    assert "/express/preview" in js
    assert "'/express/' + this.kind" in js          # → /express/{kind}/{name}
    assert "isPlaying(wsState)" in page             # :disabled gate on Fire
    assert "wsState.signals.motor_controller" in page  # Signals-tab read path


# ---- busy state from a tmp motor-state contract -------------------------------


def test_busy_state_from_tmp_motor_state_file(monkeypatch, tmp_path):
    """Write a playing M36 contract into a tmp file and confirm the page's
    read path (the /ws/state signals block, same as the Signals tab) sees
    the current primitive + a sane remaining_s."""
    path = tmp_path / "motor-state.json"
    path.write_text(json.dumps({
        "ts": time.time(),
        "current_primitive": "welcoming1",
        "kind": "emotion",
        "started_at": time.monotonic() - 0.5,
        "duration_s": 2.0,
        "motors_at_rest": False,
        "queue_depth": 2,
        "completed_count": 4,
        "last_completed_at": None,
    }))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(path))

    client = TestClient(server.app)
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    mc = msg["signals"]["motor_controller"]
    assert mc["current_primitive"] == "welcoming1"
    assert mc["kind"] == "emotion"
    assert mc["remaining_s"] is not None
    assert 0.0 <= mc["remaining_s"] <= 2.0


def test_idle_state_from_absent_motor_state_file(monkeypatch, tmp_path):
    """No contract file → motor_controller is None; the page renders its
    'offline' fallback rather than crashing."""
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "absent.json"))
    client = TestClient(server.app)
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    assert msg["signals"]["motor_controller"] is None
    r = client.get("/express")
    assert "motor controller offline" in r.text


# ---- auth tier ----------------------------------------------------------------


LAN_CLIENT = ("10.0.0.5", 12345)
FAMILY_TOKEN = "fam-token-m44"


def test_express_page_is_family_tier(monkeypatch):
    """Same FAMILY contract as the other operator tabs: 401 from a LAN
    client with no token in enforce mode, 200 with the family token, 200
    from loopback (the testclient default) without one."""
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", FAMILY_TOKEN)
    monkeypatch.delenv("REACHY_ADMIN_TOKEN", raising=False)

    lan = TestClient(server.app, client=LAN_CLIENT)
    assert lan.get("/express").status_code == 401
    assert lan.get(
        "/express", headers={"Authorization": f"Bearer {FAMILY_TOKEN}"},
    ).status_code == 200
    assert TestClient(server.app).get("/express").status_code == 200


# ---- JS served -----------------------------------------------------------------


def test_express_picker_js_served(client):
    r = client.get("/static/express_picker.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    assert "window.expressPicker" in r.text
    # And the page actually loads it.
    assert '/static/express_picker.js' in client.get("/express").text
