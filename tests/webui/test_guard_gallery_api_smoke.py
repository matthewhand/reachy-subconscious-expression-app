"""WebUI smoke: GET /guard/gallery + POST /guard/gallery/pin (Settings gallery UI).

The full route contract lives in ``tests/unit/guard/test_guard_gallery_routes.py``.
This file only checks the two endpoints the Settings gallery browser wires
(list + pin) end-to-end through TestClient, with the gallery dir isolated to
``tmp_path`` so nothing touches the live robot's ``/tmp/reachy-guard-gallery``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guard.gallery import GuardGallery
from reachy_subconscious_expression_app.webui import server


FAKE_JPEG = b"\xff\xd8\xff\xe0GALLERYSMOKE\xff\xd9"


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def gallery_dir(tmp_path, monkeypatch):
    root = tmp_path / "g"
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(root))
    return root


def test_empty_gallery_returns_count_zero(client, gallery_dir):
    r = client.get("/guard/gallery")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 0
    assert body["entries"] == []


def test_pin_after_fake_entry(client, gallery_dir):
    eid = GuardGallery().save(FAKE_JPEG, ts=42.0, body_yaw=0.1)
    assert eid

    listed = client.get("/guard/gallery")
    assert listed.status_code == 200
    body = listed.json()
    assert body["count"] == 1
    assert body.get("total_on_disk") == 1
    assert body["entries"][0]["id"] == eid
    assert body["entries"][0].get("pinned") is False

    pinned = client.post("/guard/gallery/pin", json={"eid": eid})
    assert pinned.status_code == 200
    assert pinned.json() == {"ok": True, "id": eid, "pinned": True}

    again = client.get("/guard/gallery")
    assert again.status_code == 200
    entry = again.json()["entries"][0]
    assert entry["id"] == eid
    assert entry["pinned"] is True


def test_gallery_count_excludes_disputed_unless_show_unconfirmed(client, gallery_dir):
    """count must match visible filter so More/meta are not inflated by disputed."""
    import json
    from pathlib import Path
    g = GuardGallery()
    ok_id = g.save(FAKE_JPEG, ts=10.0, body_yaw=0.0)
    bad_id = g.save(FAKE_JPEG, ts=20.0, body_yaw=0.1)
    assert ok_id and bad_id
    # Mark second frame disputed via sidecar
    side = Path(gallery_dir) / f"{bad_id}.json"
    meta = json.loads(side.read_text())
    meta["consensus"] = "disputed"
    meta["detections"] = [{"label": "person"}]
    side.write_text(json.dumps(meta))

    hidden = client.get("/guard/gallery").json()
    assert hidden["count"] == 1
    assert hidden["total_on_disk"] == 2
    assert len(hidden["entries"]) == 1
    assert hidden["entries"][0]["id"] == ok_id

    shown = client.get("/guard/gallery?show_unconfirmed=1").json()
    assert shown["count"] == 2
    assert shown["total_on_disk"] == 2
    assert len(shown["entries"]) == 2
