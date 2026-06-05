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
    assert r.json() == {"count": 0, "entries": []}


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
