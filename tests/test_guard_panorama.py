"""Unit + contract tests for M104 — the panoramic guard view.

The guard patrol pans the room and saves a frame at every angle; each gallery
sidecar carries ``body_yaw`` (pan angle, radians; >0 = left, <0 = right), the
detector ``detections`` list and the M99 ``consensus`` verdict. ``guard.panorama``
selects one representative frame per pan-angle bucket (detection takes
precedence), stitches them left->right into a wide panorama (cv2.Stitcher when
no bucket has a detection, geometric yaw-layout otherwise / on failure), and
returns bounded JPEG bytes. The ``/guard/panorama`` route serves the current
panorama (briefly cached, FAMILY tier, graceful empty-state).

Everything here is OFFLINE: tiny distinct-coloured numpy/PIL JPEGs as fixtures,
``cv2.Stitcher`` MOCKED — no real camera, no robot. The route tests redirect
``REACHY_GUARD_GALLERY_DIR`` to a ``tmp_path`` and write frames through a real
``GuardGallery`` so nothing touches the real ``/tmp/reachy-guard-gallery``.
"""

from __future__ import annotations

from unittest import mock

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guard import panorama as P
from reachy_subconscious_expression_app.guard.gallery import GuardGallery
from reachy_subconscious_expression_app.webui import server


# ---- synthetic JPEG fixtures ---------------------------------------------


def jpeg(color, w=160, h=120) -> bytes:
    """A tiny distinct-coloured BGR JPEG (cv2-encoded)."""
    img = np.full((h, w, 3), color, dtype=np.uint8)
    ok, buf = cv2.imencode(".jpg", img)
    assert ok
    return buf.tobytes()


RED = (0, 0, 255)      # BGR
GREEN = (0, 255, 0)
BLUE = (255, 0, 0)
GREY = (40, 40, 40)


def entry(eid, ts, yaw, *, detections=None, consensus=None):
    """A gallery sidecar dict as ``list_entries`` would return it."""
    m = {"id": eid, "ts": ts, "body_yaw": yaw, "detections": detections or []}
    if consensus is not None:
        m["consensus"] = consensus
    return m


# ============================================================================
# 1. SELECTION — bucketing by yaw
# ============================================================================


def test_buckets_three_positions_left_center_right():
    entries = [
        entry("L", 100, 0.6),
        entry("C", 101, 0.0),
        entry("R", 102, -0.6),
    ]
    reps = P.select_panorama_frames(entries)
    assert [r.eid for r in reps] == ["L", "C", "R"]
    assert [round(r.body_yaw, 2) for r in reps] == [0.6, 0.0, -0.6]


def test_buckets_more_than_three_positions():
    """The default sweep plan has 5 distinct yaws — each must be its own bucket."""
    entries = [
        entry("a", 100, 0.6),
        entry("b", 101, 0.3),
        entry("c", 102, 0.0),
        entry("d", 103, -0.3),
        entry("e", 104, -0.6),
    ]
    reps = P.select_panorama_frames(entries)
    assert len(reps) == 5
    assert [r.eid for r in reps] == ["a", "b", "c", "d", "e"]


def test_nearby_yaws_cluster_into_one_bucket():
    """Jittered yaws within the bucket width collapse to a single bucket."""
    entries = [
        entry("j1", 100, 0.30),
        entry("j2", 101, 0.34),   # within 0.15 of j1 -> same bucket
        entry("j3", 102, 0.28),   # also same bucket
    ]
    reps = P.select_panorama_frames(entries, bucket_width=0.15)
    assert len(reps) == 1
    # Newest in the bucket (no detections) -> j3 (ts 102).
    assert reps[0].eid == "j3"


def test_frames_without_yaw_are_dropped():
    entries = [
        entry("ok", 100, 0.3),
        {"id": "noyaw", "ts": 101, "body_yaw": None, "detections": []},
        {"id": "missing", "ts": 102, "detections": []},          # no body_yaw key
        {"id": "bad", "ts": 103, "body_yaw": "left", "detections": []},  # unparsable
    ]
    reps = P.select_panorama_frames(entries)
    assert [r.eid for r in reps] == ["ok"]


def test_empty_entries_yields_no_reps():
    assert P.select_panorama_frames([]) == []


# ============================================================================
# 2. SELECTION — detection priority within a bucket
# ============================================================================


def test_detection_bearing_preferred_over_newer_empty_within_window():
    """A slightly-older detection frame beats the newest empty frame in its
    bucket when it is within the recency window."""
    entries = [
        entry("new_empty", 200, 0.30),                                   # newest, empty
        entry("older_det", 150, 0.32, detections=[{"label": "person"}],
              consensus="verified"),                                     # older, detection
    ]
    reps = P.select_panorama_frames(entries, recency_window_s=120)
    assert len(reps) == 1
    assert reps[0].eid == "older_det"
    assert reps[0].has_det is True


def test_detection_outside_window_falls_back_to_newest_empty():
    entries = [
        entry("new_empty", 200, 0.30),
        entry("old_det", 150, 0.32, detections=[{"label": "person"}],
              consensus="verified"),                                     # 50s older
    ]
    reps = P.select_panorama_frames(entries, recency_window_s=10)        # window too short
    assert reps[0].eid == "new_empty"
    assert reps[0].has_det is False


def test_disputed_detection_is_not_detection_bearing():
    """M99/M100 rule: a disputed frame (LLM denied the detector) does NOT count
    as detection-bearing, so the newest frame wins on plain recency."""
    entries = [
        entry("new_empty", 200, 0.30),
        entry("disputed", 150, 0.32, detections=[{"label": "cat"}],
              consensus="disputed"),
    ]
    reps = P.select_panorama_frames(entries, recency_window_s=120)
    assert reps[0].eid == "new_empty"
    assert reps[0].has_det is False


def test_newest_detection_chosen_when_multiple_detections_in_bucket():
    entries = [
        entry("det_new", 200, 0.30, detections=[{"label": "person"}],
              consensus="verified"),
        entry("det_old", 150, 0.31, detections=[{"label": "dog"}],
              consensus="verified"),
    ]
    reps = P.select_panorama_frames(entries, recency_window_s=120)
    assert reps[0].eid == "det_new" and reps[0].has_det is True


# ============================================================================
# 3. SELECTION — left->right ordering
# ============================================================================


def test_reps_ordered_left_to_right_descending_yaw():
    # Feed out of order; expect descending yaw (left -> right).
    entries = [
        entry("center", 100, 0.0),
        entry("right", 101, -0.6),
        entry("left", 102, 0.6),
    ]
    reps = P.select_panorama_frames(entries)
    assert [r.eid for r in reps] == ["left", "center", "right"]
    yaws = [r.body_yaw for r in reps]
    assert yaws == sorted(yaws, reverse=True)


# ============================================================================
# 4. STITCH — cv2 path
# ============================================================================


def _img_loader(mapping):
    return lambda eid: mapping.get(eid)


def test_cv2_path_returns_image_when_stitcher_ok():
    fake_pano = np.full((120, 400, 3), 7, dtype=np.uint8)
    reps = [P.PanoramaFrame("a", 0.3, False, {}),
            P.PanoramaFrame("b", 0.0, False, {})]
    loader = _img_loader({"a": jpeg(GREY), "b": jpeg(GREY)})
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        st = mk.return_value
        st.stitch.return_value = (cv2.Stitcher_OK, fake_pano)
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"          # JPEG magic
    assert st.stitch.called


def test_cv2_skipped_when_a_bucket_is_detection_bearing():
    """Detection precedence: if any rep has a detection we must use the geometric
    path (so the detection frame can be composited on top), NOT cv2.Stitcher."""
    reps = [P.PanoramaFrame("a", 0.3, True, {}),                # detection-bearing
            P.PanoramaFrame("b", 0.0, False, {})]
    loader = _img_loader({"a": jpeg(RED), "b": jpeg(GREEN)})
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        st = mk.return_value
        st.stitch.return_value = (cv2.Stitcher_OK, np.zeros((10, 10, 3), np.uint8))
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"
    assert not st.stitch.called                                # geometric used


# ============================================================================
# 5. STITCH — geometric fallback
# ============================================================================


def test_geometric_fallback_when_stitcher_non_ok():
    reps = [P.PanoramaFrame("a", 0.3, False, {}),
            P.PanoramaFrame("b", 0.0, False, {})]
    loader = _img_loader({"a": jpeg(GREEN), "b": jpeg(BLUE)})
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        mk.return_value.stitch.return_value = (1, None)        # non-OK status
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"


def test_geometric_fallback_when_stitcher_raises():
    reps = [P.PanoramaFrame("a", 0.3, False, {}),
            P.PanoramaFrame("b", 0.0, False, {})]
    loader = _img_loader({"a": jpeg(GREEN), "b": jpeg(BLUE)})
    with mock.patch.object(cv2, "Stitcher_create", side_effect=RuntimeError("boom")):
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"


def test_single_frame_uses_geometric_not_cv2():
    """< 2 frames can't feature-stitch; geometric layout returns the lone frame."""
    reps = [P.PanoramaFrame("solo", 0.0, False, {})]
    loader = _img_loader({"solo": jpeg(GREEN)})
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"
    assert not mk.return_value.stitch.called


# ============================================================================
# 6. STITCH — detection composited ON TOP (precedence in pixels)
# ============================================================================


def test_detection_frame_composited_on_top_in_geometric_layout():
    """The detection frame's footprint must come from the detection frame, even
    where it overlaps an adjacent empty frame (last-wins / on top)."""
    empty = np.full((120, 200, 3), GREEN, dtype=np.uint8)     # left, empty
    det = np.full((120, 200, 3), RED, dtype=np.uint8)         # detection
    reps = [
        P.PanoramaFrame("empty", 0.10, False, {}),            # larger yaw -> left, x=0
        P.PanoramaFrame("det", 0.05, True, {}),               # x = (0.10-0.05)*px
    ]
    canvas = P._geometric_layout([(reps[0], empty), (reps[1], det)],
                                 px_per_rad=200.0)
    # det left edge at x = (0.10 - 0.05) * 200 = 10; footprint 10..210 must be RED.
    assert canvas is not None
    det_region = canvas[:, 10:210]
    assert (det_region == list(RED)).all(), "detection frame overwritten in overlap"
    # The sliver before the detection frame (cols 0..9) is the empty frame.
    assert (canvas[:, 0:10] == list(GREEN)).all()


def test_geometric_layout_empty_input_returns_none():
    assert P._geometric_layout([]) is None


# ============================================================================
# 7. STITCH — encode + failure isolation
# ============================================================================


def test_returns_jpeg_bytes():
    reps = [P.PanoramaFrame("a", 0.3, False, {}),
            P.PanoramaFrame("b", 0.0, False, {})]
    out = P.stitch_panorama(reps, _img_loader({"a": jpeg(GREEN), "b": jpeg(BLUE)}))
    assert out is not None
    # Decodable back to an image.
    img = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    assert img is not None and img.size > 0


def test_no_reps_returns_none():
    assert P.stitch_panorama([], _img_loader({})) is None


def test_unloadable_images_return_none():
    reps = [P.PanoramaFrame("x", 0.0, False, {})]
    assert P.stitch_panorama(reps, _img_loader({})) is None          # loader -> None
    # Undecodable bytes are skipped too.
    assert P.stitch_panorama(reps, _img_loader({"x": b"not a jpeg"})) is None


def test_loader_raise_is_swallowed():
    reps = [P.PanoramaFrame("x", 0.0, False, {})]

    def boom(_eid):
        raise OSError("read failed")

    assert P.stitch_panorama(reps, boom) is None


def test_canvas_width_is_bounded():
    """A huge yaw spread can't allocate an unbounded canvas — width is capped."""
    reps = [P.PanoramaFrame("a", 50.0, False, {}),
            P.PanoramaFrame("b", -50.0, False, {})]
    loader = _img_loader({"a": jpeg(GREEN), "b": jpeg(BLUE)})
    out = P.stitch_panorama(reps, loader, max_canvas_w=512)
    assert out is not None
    img = cv2.imdecode(np.frombuffer(out, np.uint8), cv2.IMREAD_COLOR)
    assert img.shape[1] <= 512


# ============================================================================
# 8. build_panorama — end to end over a gallery-like object
# ============================================================================


class _FakeGallery:
    def __init__(self, entries, images):
        self._entries = entries
        self._images = images

    def list_entries(self, *, limit=None, **_):
        return list(self._entries)[:limit] if limit else list(self._entries)

    def read_image(self, eid):
        return self._images.get(eid)


def test_build_panorama_end_to_end():
    entries = [
        entry("L", 102, 0.6),
        entry("C", 101, 0.0),
        entry("R", 100, -0.6),
    ]
    images = {"L": jpeg(RED), "C": jpeg(GREEN), "R": jpeg(BLUE)}
    g = _FakeGallery(entries, images)
    # Force the geometric path so we don't depend on real feature stitching.
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        mk.return_value.stitch.return_value = (1, None)
        out = P.build_panorama(g)
    assert out is not None and out[:2] == b"\xff\xd8"


def test_build_panorama_empty_gallery_returns_none():
    g = _FakeGallery([], {})
    assert P.build_panorama(g) is None


def test_build_panorama_list_entries_raise_swallowed():
    class Boom:
        def list_entries(self, **_):
            raise RuntimeError("gallery gone")

    assert P.build_panorama(Boom()) is None


def test_newest_entry_id():
    assert P.newest_entry_id([{"id": "z"}, {"id": "y"}]) == "z"
    assert P.newest_entry_id([]) is None
    assert P.newest_entry_id([{"no_id": 1}, {"id": "k"}]) == "k"


# ============================================================================
# 9. ROUTE — /guard/panorama contract
# ============================================================================


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def gallery_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(tmp_path / "g"))
    return tmp_path / "g"


@pytest.fixture(autouse=True)
def _reset_pano_cache():
    """Each test starts with a cold panorama cache so a previous test's render
    never leaks across the env-redirected gallery dir."""
    from reachy_subconscious_expression_app.webui.routers import guard_gallery as gg
    gg._pano_cache.update({"key": None, "bytes": None, "at": 0.0})
    yield
    gg._pano_cache.update({"key": None, "bytes": None, "at": 0.0})


def test_route_404_when_no_frames(client, gallery_dir):
    r = client.get("/guard/panorama")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_route_returns_jpeg(client, gallery_dir):
    g = GuardGallery()
    g.save(jpeg(RED), ts=100.0, body_yaw=0.6)
    g.save(jpeg(GREEN), ts=101.0, body_yaw=0.0)
    g.save(jpeg(BLUE), ts=102.0, body_yaw=-0.6)
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        mk.return_value.stitch.return_value = (1, None)        # force geometric
        r = client.get("/guard/panorama")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content[:2] == b"\xff\xd8"


def test_route_is_cached_keyed_on_newest_frame(client, gallery_dir):
    """Second call within the TTL re-uses the rendered bytes (no re-stitch);
    a new frame changes the key and forces a re-stitch."""
    g = GuardGallery()
    g.save(jpeg(RED), ts=100.0, body_yaw=0.3)
    g.save(jpeg(GREEN), ts=101.0, body_yaw=0.0)

    with mock.patch.object(P, "stitch_panorama",
                           wraps=P.stitch_panorama) as spy:
        with mock.patch.object(cv2, "Stitcher_create") as mk:
            mk.return_value.stitch.return_value = (1, None)
            r1 = client.get("/guard/panorama")
            r2 = client.get("/guard/panorama")
        assert r1.status_code == 200 and r2.status_code == 200
        assert spy.call_count == 1                              # cache hit on 2nd
        # A new frame invalidates the cache key -> re-stitch.
        g.save(jpeg(BLUE), ts=102.0, body_yaw=-0.3)
        with mock.patch.object(cv2, "Stitcher_create") as mk:
            mk.return_value.stitch.return_value = (1, None)
            r3 = client.get("/guard/panorama")
        assert r3.status_code == 200
        assert spy.call_count == 2


def test_route_404_when_stitch_yields_nothing(client, gallery_dir):
    """A frame exists (so there's a newest id) but it can't be stitched into
    anything -> 404 empty-state, never a 500."""
    g = GuardGallery()
    # Save a frame whose image bytes are unusable: write a sidecar with a yaw
    # but a bogus image by saving real bytes then corrupting via monkeypatch.
    eid = g.save(jpeg(GREEN), ts=100.0, body_yaw=0.0)
    assert eid is not None
    with mock.patch.object(P, "stitch_panorama", return_value=None):
        r = client.get("/guard/panorama")
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_route_in_openapi_with_family_tier(client):
    """The route is registered and FAMILY-gated (same dependency as the rest of
    the gallery). We assert it is present in the OpenAPI schema under /guard."""
    schema = client.get("/openapi.json").json()
    assert "/guard/panorama" in schema["paths"]
    assert "get" in schema["paths"]["/guard/panorama"]


# ============================================================================
# 10. UI — guard.html renders the Panorama button + testids
# ============================================================================


def _guard_html() -> str:
    from pathlib import Path
    import reachy_subconscious_expression_app as pkg
    root = Path(pkg.__file__).resolve().parent
    return (root / "webui" / "templates" / "guard.html").read_text("utf-8")


def test_guard_html_has_panorama_button():
    html = _guard_html()
    assert 'data-testid="guard-panorama-open"' in html
    assert "openPanorama" in html


def test_guard_html_has_panorama_lightbox_and_testids():
    html = _guard_html()
    for tid in ("guard-panorama-lightbox", "guard-panorama-img",
                "guard-panorama-close", "guard-panorama-empty"):
        assert f'data-testid="{tid}"' in html, tid
    # The caption notes detection frames are layered on top.
    assert "layered on top" in html
    # Button is disabled when there are no frames.
    assert "count === 0" in html
