"""Contract tests for the M86 guard-gallery WebUI routes.

The gallery is the durable companion to ``/guard/stream``: it lists every
frame the patrol saved and serves each by id. Unlike the stream it is NOT
gated on guard mode being currently engaged (it's a historical record), so
these tests confirm it reads back whatever the guardian wrote to the tmpfs
gallery dir.

Hermetic: ``REACHY_GUARD_GALLERY_DIR`` is redirected to a ``tmp_path`` and the
frames are written through a real ``GuardGallery`` — nothing touches the real
``/tmp/reachy-guard-gallery``.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guard.gallery import GuardGallery
from reachy_subconscious_expression_app.webui import server


FAKE_JPEG = b"\xff\xd8\xff\xe0GALLERYBYTES\xff\xd9"


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def gallery_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(tmp_path / "g"))
    return tmp_path / "g"


def test_gallery_empty(client, gallery_dir):
    r = client.get("/guard/gallery")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 0
    assert body["entries"] == []
    assert body["offset"] == 0 and body["limit"] == 60


def test_gallery_lists_saved_frames_newest_first(client, gallery_dir):
    g = GuardGallery()
    g.save(FAKE_JPEG, ts=10.0, body_yaw=0.3, head_hint="level")
    g.save(FAKE_JPEG, ts=20.0, body_yaw=-0.6, head_hint="level")

    r = client.get("/guard/gallery")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert [e["ts"] for e in body["entries"]] == [20.0, 10.0]
    assert body["entries"][0]["body_yaw"] == -0.6


def test_gallery_pagination_pages_and_reports_total(client, gallery_dir):
    g = GuardGallery()
    for i in range(5):
        g.save(FAKE_JPEG, ts=float(i))               # ts 0..4
    # page 1: newest two; count is the TOTAL, not the page size
    r = client.get("/guard/gallery?offset=0&limit=2")
    body = r.json()
    assert body["count"] == 5 and body["limit"] == 2
    assert [e["ts"] for e in body["entries"]] == [4.0, 3.0]
    # page 2
    r = client.get("/guard/gallery?offset=2&limit=2")
    assert [e["ts"] for e in r.json()["entries"]] == [2.0, 1.0]
    # limit is clamped to <= 200 so a caller can't demand the whole RAM gallery
    r = client.get("/guard/gallery?limit=99999")
    assert r.json()["limit"] == 200


def test_gallery_image_roundtrip(client, gallery_dir):
    eid = GuardGallery().save(FAKE_JPEG, ts=5.0, body_yaw=0.0)

    r = client.get(f"/guard/gallery/image/{eid}")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == FAKE_JPEG


def test_gallery_image_404_for_unknown_id(client, gallery_dir):
    # Well-formed id but absent.
    r = client.get("/guard/gallery/image/0000000000000-0001")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_gallery_image_404_for_malformed_id(client, gallery_dir):
    # Bad shape -> read_image rejects -> 404 (no traversal).
    r = client.get("/guard/gallery/image/not-an-id")
    assert r.status_code == 404


def test_gallery_pin_and_unpin_roundtrip(client, gallery_dir):
    """M100 — POST /guard/gallery/pin sets the sidecar pin; pinned=false clears
    it. The pin survives in the listed entry metadata."""
    import json

    eid = GuardGallery().save(FAKE_JPEG, ts=5.0)

    r = client.post("/guard/gallery/pin", json={"eid": eid})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True and body["id"] == eid and body["pinned"] is True
    side = json.loads((gallery_dir / f"{eid}.json").read_text())
    assert side["pinned"] is True

    r = client.post("/guard/gallery/pin", json={"eid": eid, "pinned": False})
    assert r.status_code == 200 and r.json()["pinned"] is False
    side = json.loads((gallery_dir / f"{eid}.json").read_text())
    assert side["pinned"] is False


def test_gallery_pin_default_is_true(client, gallery_dir):
    """Omitting ``pinned`` pins the frame (the common one-click 'keep' case)."""
    import json

    eid = GuardGallery().save(FAKE_JPEG, ts=5.0)
    r = client.post("/guard/gallery/pin", json={"eid": eid})
    assert r.status_code == 200 and r.json()["pinned"] is True
    assert json.loads((gallery_dir / f"{eid}.json").read_text())["pinned"] is True


def test_gallery_pin_404_for_unknown_id(client, gallery_dir):
    # Well-formed id but absent -> the sidecar patch fails -> 404.
    r = client.post("/guard/gallery/pin",
                    json={"eid": "0000000000000-0001"})
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_gallery_pin_404_for_malformed_id(client, gallery_dir):
    # Bad shape -> pin() rejects the id -> 404 (no traversal).
    r = client.post("/guard/gallery/pin", json={"eid": "../etc/passwd"})
    assert r.status_code == 404
    assert r.json()["ok"] is False

