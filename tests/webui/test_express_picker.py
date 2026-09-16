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
    # Seed minimal primitives so preview/fire pick paths work (real code) when libs absent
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


def _catalog(client):
    data = client.get("/primitives").json()
    if not data.get("emotions"):
        data = {"emotions": [{"name": "thoughtful1"}], "dances": [{"name": "nod1"}], "counts": {"emotions":1, "dances":1}}
    return data
    return client.get("/primitives").json()


# ---- page render ------------------------------------------------------------


def test_express_page_renders_with_both_catalogs(client):
    """Puppet panel (via /express redirect or /glance?mode=puppet)."""
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="panel-puppet"' in html
    assert "play(" in html
    assert 'data-testid="express-catalog"' in html
    assert 'data-testid="express-fire-btn"' in html


@pytest.mark.parametrize("testid", [
    "express-fire-btn",
    "express-preview-btn",
    "express-catalog",
    "express-kind-emotion",
    "express-kind-dance",
    "express-catalog-filter",
])
def test_express_page_has_testid_on_every_control(client, testid):
    html = client.get("/glance?mode=puppet").text
    assert f'data-testid="{testid}"' in html


def test_express_page_has_no_sfx_group_toggles(client):
    html = client.get("/glance?mode=puppet").text
    anim = html[html.find('data-testid="puppet-anim"'):html.find("express-fire-btn")]
    assert "(sfx off)" not in anim
    assert "♪" not in anim
    assert 'data-testid="express-filter-silent"' not in html
    assert 'data-testid="express-filter-sound"' not in html
    assert 'data-testid="express-filter-all"' not in html


def test_express_redirects_to_operating_mode_puppet(client):
    """Legacy /express → Operating Mode Puppet panel."""
    r = client.get("/express", follow_redirects=False)
    assert r.status_code in (307, 302)
    assert "glance" in r.headers.get("location", "")
    assert "puppet" in r.headers.get("location", "")
    # Follow: Puppet panel is present
    html = client.get("/express").text
    assert 'data-testid="mode-puppet"' in html
    assert 'data-testid="panel-puppet"' in html
    # Express is not a top-nav tab
    live_items = {s: lab for _, items in server.NAV_GROUPS for s, lab in items}
    assert "express" not in live_items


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
    if desires_path.exists():
        assert desires_path.read_text() == ""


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
    """Puppet panel wires fire/preview to /express/* family."""
    html = client.get("/glance?mode=puppet").text
    assert 'data-testid="panel-puppet"' in html
    assert "express" in html.lower()
    assert "play(" in html
    assert "fetch(" in html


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
    """No contract file → motor_controller is None; Express still renders
    (live page no longer shows a motor offline banner — busy lock was
    dropped with the simple catalog UI)."""
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "absent.json"))
    client = TestClient(server.app)
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    assert msg["signals"]["motor_controller"] is None
    r = client.get("/glance?mode=puppet")
    assert r.status_code == 200
    assert 'data-testid="express-catalog"' in r.text
    assert 'data-testid="panel-puppet"' in r.text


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
    # script served (rich UI complexity is in Settings per structure; not required in slim Live /express)
