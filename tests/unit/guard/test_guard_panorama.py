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


def test_cv2_path_returns_image_when_stitcher_ok(monkeypatch):
    # M110: cv2 is the FADE-OFF path now (it cannot express per-frame recency),
    # so disable the fade to exercise the feature-based stitch.
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "0")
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


def test_cv2_skipped_when_fade_enabled_all_empty(monkeypatch):
    """M110: with the recency fade ON (default), even an all-empty multi-frame
    panorama uses the GEOMETRIC path (cv2 reprojects/blends away per-frame
    identity and so cannot fade by age). cv2 is reserved for fade_s<=0."""
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "20")
    reps = [P.PanoramaFrame("a", 0.3, False, {"ts": 100.0}),
            P.PanoramaFrame("b", 0.0, False, {"ts": 130.0})]
    loader = _img_loader({"a": jpeg(GREY), "b": jpeg(GREY)})
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        st = mk.return_value
        st.stitch.return_value = (cv2.Stitcher_OK, np.zeros((10, 10, 3), np.uint8))
        out = P.stitch_panorama(reps, loader)
    assert out is not None and out[:2] == b"\xff\xd8"
    assert not st.stitch.called                                # geometric used (faded)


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
    """Each test starts with a cold panorama + sessions cache so a previous
    test's render never leaks across the env-redirected gallery dir."""
    from reachy_subconscious_expression_app.webui.routers import guard_gallery as gg
    gg._pano_cache.update({"key": None, "bytes": None, "at": 0.0})
    gg._sessions_cache.update({"key": None, "list": None, "at": 0.0})
    yield
    gg._pano_cache.update({"key": None, "bytes": None, "at": 0.0})
    gg._sessions_cache.update({"key": None, "list": None, "at": 0.0})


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


# ============================================================================
# 11. M109 — per-session grouping + per-session stitch
# ============================================================================


def sentry(eid, ts, yaw, session, *, detections=None, consensus=None):
    """A gallery sidecar dict WITH a ``session`` id (M109 grouping)."""
    m = entry(eid, ts, yaw, detections=detections, consensus=consensus)
    m["session"] = session
    return m


def test_group_by_session_newest_session_first():
    entries = [
        sentry("b2", 205, 0.0, "sess-200"),    # newest session, newest frame
        sentry("b1", 201, 0.3, "sess-200"),
        sentry("a2", 120, 0.0, "sess-100"),    # older session
        sentry("a1", 100, 0.3, "sess-100"),
    ]
    grouped = P.group_entries_by_session(entries)
    assert [sid for sid, _ in grouped] == ["sess-200", "sess-100"]
    # members keep newest-first order within the session
    assert [m["id"] for m in grouped[0][1]] == ["b2", "b1"]
    assert [m["id"] for m in grouped[1][1]] == ["a2", "a1"]


def test_group_by_session_drops_frames_without_session():
    entries = [
        sentry("ok", 100, 0.3, "sess-1"),
        {"id": "nosess", "ts": 101, "body_yaw": 0.0, "detections": []},
        {"id": "blank", "ts": 102, "body_yaw": 0.0, "session": "  ",
         "detections": []},
    ]
    grouped = P.group_entries_by_session(entries)
    assert [sid for sid, _ in grouped] == ["sess-1"]
    assert [m["id"] for m in grouped[0][1]] == ["ok"]


def test_group_by_session_empty():
    assert P.group_entries_by_session([]) == []


def test_group_by_session_orders_by_newest_member_even_when_interleaved():
    """A session's frames may be interleaved in the scan window; ordering uses
    each session's NEWEST member ts, not first-seen."""
    entries = [
        sentry("x", 300, 0.0, "sess-A"),   # newest overall -> sess-A first
        sentry("y", 250, 0.0, "sess-B"),
        sentry("z", 290, 0.0, "sess-B"),   # sess-B's real newest (290) < 300
    ]
    grouped = P.group_entries_by_session(entries)
    assert [sid for sid, _ in grouped] == ["sess-A", "sess-B"]


class _SessionGallery:
    """A FakeGallery whose entries carry session ids (newest-first)."""

    def __init__(self, entries, images):
        self._entries = entries
        self._images = images

    def list_entries(self, *, limit=None, **_):
        return list(self._entries)[:limit] if limit else list(self._entries)

    def read_image(self, eid):
        return self._images.get(eid)


def test_list_sessions_newest_first_with_counts():
    entries = [
        sentry("b2", 205, 0.0, "sess-200"),
        sentry("b1", 201, 0.3, "sess-200"),
        sentry("a1", 100, 0.3, "sess-100"),
    ]
    g = _SessionGallery(entries, {})
    sessions = P.list_sessions(g)
    assert [s["session"] for s in sessions] == ["sess-200", "sess-100"]
    assert sessions[0]["count"] == 2 and sessions[1]["count"] == 1
    assert sessions[0]["latest_ts"] == 205 and sessions[1]["latest_ts"] == 100


def test_list_sessions_bounded():
    entries = [sentry(f"e{i}", 100 + i, 0.0, f"sess-{i}") for i in range(5)]
    g = _SessionGallery(entries, {})
    sessions = P.list_sessions(g, sessions_limit=2)
    assert len(sessions) == 2
    # newest first: highest ts == sess-4, then sess-3
    assert [s["session"] for s in sessions] == ["sess-4", "sess-3"]


def test_list_sessions_empty_gallery():
    assert P.list_sessions(_SessionGallery([], {})) == []


def test_list_sessions_swallows_list_entries_raise():
    class Boom:
        def list_entries(self, **_):
            raise RuntimeError("gone")

    assert P.list_sessions(Boom()) == []


def test_latest_session_id():
    entries = [
        sentry("b1", 205, 0.0, "sess-200"),
        sentry("a1", 100, 0.0, "sess-100"),
    ]
    g = _SessionGallery(entries, {})
    assert P.latest_session_id(g) == "sess-200"
    assert P.latest_session_id(_SessionGallery([], {})) is None


def test_build_panorama_for_session_filters_to_that_session():
    """Only the named session's frames are stitched; other sessions ignored."""
    entries = [
        sentry("L", 205, 0.6, "sess-200"),
        sentry("R", 204, -0.6, "sess-200"),
        sentry("other", 100, 0.0, "sess-100"),   # different session
    ]
    images = {"L": jpeg(RED), "R": jpeg(BLUE), "other": jpeg(GREEN)}
    g = _SessionGallery(entries, images)
    with mock.patch.object(P, "select_panorama_frames",
                           wraps=P.select_panorama_frames) as spy:
        with mock.patch.object(cv2, "Stitcher_create") as mk:
            mk.return_value.stitch.return_value = (1, None)   # geometric
            out = P.build_panorama_for_session(g, "sess-200")
    assert out is not None and out[:2] == b"\xff\xd8"
    # select got ONLY the two sess-200 frames
    passed = spy.call_args[0][0]
    assert {m["id"] for m in passed} == {"L", "R"}


def test_build_panorama_for_session_preserves_detection_on_top():
    """A detection-bearing frame in the session forces the geometric path (cv2
    skipped) so it composites on top — the M104 precedence, per session."""
    entries = [
        sentry("empty", 205, 0.10, "sess-1"),
        sentry("det", 204, 0.05, "sess-1",
               detections=[{"label": "person"}], consensus="verified"),
    ]
    images = {"empty": jpeg(GREEN), "det": jpeg(RED)}
    g = _SessionGallery(entries, images)
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        st = mk.return_value
        st.stitch.return_value = (cv2.Stitcher_OK, np.zeros((10, 10, 3), np.uint8))
        out = P.build_panorama_for_session(g, "sess-1")
    assert out is not None and out[:2] == b"\xff\xd8"
    assert not st.stitch.called          # geometric used (detection on top)


def test_build_panorama_for_session_unknown_session_returns_none():
    entries = [sentry("a", 100, 0.0, "sess-1")]
    g = _SessionGallery(entries, {"a": jpeg(GREEN)})
    assert P.build_panorama_for_session(g, "sess-NOPE") is None
    assert P.build_panorama_for_session(g, "") is None


def test_build_panorama_for_session_swallows_list_entries_raise():
    class Boom:
        def list_entries(self, **_):
            raise RuntimeError("gone")

        def read_image(self, eid):
            return None

    assert P.build_panorama_for_session(Boom(), "sess-1") is None


# ============================================================================
# 12. M109 — routes: /guard/panorama?session= + /guard/panorama/sessions
# ============================================================================


def test_route_panorama_no_session_unchanged_recent_behaviour(client, gallery_dir):
    """Back-compat: with NO ?session=, the route stitches the recent frames
    across whatever sessions exist — the M104 behaviour, byte-for-byte path."""
    g = GuardGallery()
    g.new_session(100.0)
    g.save(jpeg(RED), ts=100.0, body_yaw=0.6)
    g.new_session(200.0)
    g.save(jpeg(BLUE), ts=200.0, body_yaw=-0.6)
    with mock.patch.object(P, "build_panorama_for_session") as per_sess:
        with mock.patch.object(cv2, "Stitcher_create") as mk:
            mk.return_value.stitch.return_value = (1, None)
            r = client.get("/guard/panorama")
    assert r.status_code == 200 and r.headers["content-type"] == "image/jpeg"
    # the no-session path must NOT route through the per-session builder
    assert not per_sess.called


def test_route_panorama_session_filters_to_that_session(client, gallery_dir):
    g = GuardGallery()
    g.new_session(100.0)
    g.save(jpeg(GREEN), ts=100.0, body_yaw=0.0)
    sid = g.new_session(200.0)
    g.save(jpeg(RED), ts=200.0, body_yaw=0.6)
    g.save(jpeg(BLUE), ts=201.0, body_yaw=-0.6)
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        mk.return_value.stitch.return_value = (1, None)        # geometric
        r = client.get("/guard/panorama", params={"session": sid})
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content[:2] == b"\xff\xd8"


def test_route_panorama_unknown_session_404(client, gallery_dir):
    g = GuardGallery()
    g.new_session(100.0)
    g.save(jpeg(GREEN), ts=100.0, body_yaw=0.0)
    r = client.get("/guard/panorama", params={"session": "sess-NOPE"})
    assert r.status_code == 404
    assert r.json()["ok"] is False


def test_route_panorama_session_cache_separate_from_recent(client, gallery_dir):
    """The session and recent panoramas use distinct cache keys, so requesting
    one doesn't serve the other's bytes."""
    g = GuardGallery()
    sid = g.new_session(100.0)
    g.save(jpeg(RED), ts=100.0, body_yaw=0.3)
    g.save(jpeg(GREEN), ts=101.0, body_yaw=0.0)
    with mock.patch.object(cv2, "Stitcher_create") as mk:
        mk.return_value.stitch.return_value = (1, None)
        r_recent = client.get("/guard/panorama")
        r_session = client.get("/guard/panorama", params={"session": sid})
    assert r_recent.status_code == 200 and r_session.status_code == 200
    from reachy_subconscious_expression_app.webui.routers import guard_gallery as gg
    # the last write to the one-entry cache is the session request's key
    assert gg._pano_cache["key"].endswith("|" + sid)


def test_route_sessions_list_newest_first(client, gallery_dir):
    g = GuardGallery()
    g.new_session(100.0)
    g.save(FAKE_JPEG := jpeg(GREEN), ts=100.0, body_yaw=0.0)
    g.save(jpeg(GREEN), ts=101.0, body_yaw=0.3)
    s2 = g.new_session(200.0)
    g.save(jpeg(RED), ts=200.0, body_yaw=0.0)
    r = client.get("/guard/panorama/sessions")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    sessions = body["sessions"]
    # newest session first
    assert sessions[0]["session"] == s2
    assert sessions[0]["count"] == 1 and sessions[0]["latest_ts"] == 200.0
    assert sessions[1]["count"] == 2


def test_route_sessions_list_empty_gallery_is_200(client, gallery_dir):
    r = client.get("/guard/panorama/sessions")
    assert r.status_code == 200
    assert r.json() == {"count": 0, "sessions": []}


def test_route_sessions_in_openapi_with_family_tier(client):
    schema = client.get("/openapi.json").json()
    assert "/guard/panorama/sessions" in schema["paths"]
    assert "get" in schema["paths"]["/guard/panorama/sessions"]


# ============================================================================
# 13. M109 — guard.html renders the panorama MODE view + toggle + session pager
# ============================================================================


def test_guard_html_has_panorama_mode_toggle():
    html = _guard_html()
    assert 'data-testid="guard-panorama-mode-toggle"' in html
    assert "togglePanoMode" in html
    # the quick toggle PUTs the registry key without leaving the tab
    assert "/config/guard_panorama_mode" in html
    assert "guard_panorama_mode" in html        # read in loadArm


def test_guard_html_renders_mode_on_panorama_view_and_testids():
    html = _guard_html()
    for tid in ("guard-panorama-mode-view", "guard-panorama-main",
                "guard-panorama-main-img", "guard-panorama-mode-empty"):
        assert f'data-testid="{tid}"' in html, tid
    # ON-state gated on panoMode; the main view loads a per-session panorama
    assert 'x-show="panoMode"' in html
    assert "/guard/panorama?session=" in html
    assert "loadSessionPanorama" in html
    assert "selectSession" in html


def test_guard_html_renders_mode_off_recent_strip_state():
    html = _guard_html()
    # OFF state wrapper gates the byte-identical recent strip + Panorama button
    assert 'data-testid="guard-gallery-strip-mode"' in html
    assert 'x-show="!panoMode"' in html
    # the M104 recent strip + one-off Panorama button survive unchanged
    assert 'data-testid="guard-recent-strip"' in html
    assert 'data-testid="guard-panorama-open"' in html


def test_guard_html_renders_session_list_and_pager_testids():
    html = _guard_html()
    for tid in ("guard-session-list", "guard-session-thumb", "guard-session-empty",
                "guard-session-pager", "guard-session-page-first",
                "guard-session-page-prev", "guard-session-page-info",
                "guard-session-page-next", "guard-session-page-last"):
        assert f'data-testid="{tid}"' in html, tid
    # the session pager is driven by /guard/panorama/sessions
    assert "/guard/panorama/sessions" in html
    assert "fetchSessions" in html
    assert "sessPageItems" in html


def test_guard_html_preserves_all_prior_gallery_testids():
    """M109 must not disturb M100 pin / M104 panorama lightbox / M105 pager /
    M107 three-zone testids."""
    html = _guard_html()
    for tid in (
        # M107 three zones
        "guard-zone-live", "guard-zone-gallery", "guard-zone-controls",
        # M104 one-off panorama
        "guard-panorama-open", "guard-panorama-lightbox", "guard-panorama-img",
        "guard-panorama-close", "guard-panorama-empty",
        # M105 paginated browse-all + lightbox
        "guard-browse-all", "guard-lightbox", "guard-gallery-grid",
        "guard-pager", "guard-page-first", "guard-page-last", "guard-page-info",
        # M100 pin
        "guard-lightbox-pin",
        # M102 pan
        "guard-pan-controls", "guard-pan-left", "guard-pan-center",
        "guard-pan-right",
    ):
        assert f'data-testid="{tid}"' in html, tid


# ============================================================================
# M110 — live/dynamic panorama recency fade (server-side age->alpha)
# ============================================================================

def test_alpha_for_newest_full_older_dims_det_holds_higher():
    """Newest frame (age 0) is full brightness; older empties fall to a low
    floor; detection frames hold a higher floor over a longer window; a
    non-positive window disables the fade entirely."""
    # newest -> 1.0 for both empty and detection
    assert P._alpha_for(0.0, False, 20.0) == 1.0
    assert P._alpha_for(0.0, True, 20.0) == 1.0
    # monotonic decrease for empties as age grows
    a_mid = P._alpha_for(10.0, False, 20.0)
    a_old = P._alpha_for(30.0, False, 20.0)
    assert 1.0 > a_mid > a_old
    # empty bottoms out at FADE_FLOOR past the window
    assert a_old == P.FADE_FLOOR
    # at equal (old) age a detection stays brighter than an empty
    assert P._alpha_for(30.0, True, 20.0) > P._alpha_for(30.0, False, 20.0)
    assert P._alpha_for(30.0, True, 20.0) >= P.DET_FADE_FLOOR
    # window <= 0 disables the fade (always full brightness)
    assert P._alpha_for(999.0, False, 0.0) == 1.0
    assert P._alpha_for(999.0, True, -5.0) == 1.0


def _green(canvas, x0, x1):
    """Max green-channel value over a column band (frames here are pure green)."""
    return int(canvas[:, x0:x1, 1].max())


def test_recency_fade_dims_older_empty_keeps_newest_bright(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "20")
    old = np.full((120, 200, 3), GREEN, dtype=np.uint8)   # older -> should dim
    new = np.full((120, 200, 3), GREEN, dtype=np.uint8)   # newest -> full bright
    reps = [
        P.PanoramaFrame("old", 1.0, False, {"ts": 100.0}),   # larger yaw -> left, x=0
        P.PanoramaFrame("new", 0.0, False, {"ts": 130.0}),   # newest, x=200
    ]
    canvas = P._geometric_layout([(reps[0], old), (reps[1], new)], px_per_rad=200.0)
    assert canvas is not None
    # newest frame (cols 200..400) at full brightness
    assert _green(canvas, 200, 400) == 255
    # old empty (cols 0..200), age 30 >= window 20 -> floor 0.25 -> ~63
    assert _green(canvas, 0, 200) == int(255 * P.FADE_FLOOR)


def test_recency_fade_disabled_when_window_non_positive(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "0")
    old = np.full((120, 200, 3), GREEN, dtype=np.uint8)
    new = np.full((120, 200, 3), GREEN, dtype=np.uint8)
    reps = [
        P.PanoramaFrame("old", 1.0, False, {"ts": 100.0}),
        P.PanoramaFrame("new", 0.0, False, {"ts": 130.0}),
    ]
    canvas = P._geometric_layout([(reps[0], old), (reps[1], new)], px_per_rad=200.0)
    assert canvas is not None
    # fade off: both frames keep full brightness despite the ts delta
    assert _green(canvas, 0, 200) == 255
    assert _green(canvas, 200, 400) == 255


def test_detection_holds_brightness_vs_equally_aged_empty(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "20")
    newest = P.PanoramaFrame("new", 0.0, False, {"ts": 130.0})   # x=200, full bright
    new_img = np.full((120, 200, 3), GREEN, dtype=np.uint8)
    old_img = np.full((120, 200, 3), GREEN, dtype=np.uint8)
    # Same age (30s) for the old frame in each layout; only has_det differs.
    old_empty = P.PanoramaFrame("oe", 1.0, False, {"ts": 100.0})  # x=0
    old_det = P.PanoramaFrame("od", 1.0, True, {"ts": 100.0})     # x=0
    cv_e = P._geometric_layout([(old_empty, old_img), (newest, new_img)], px_per_rad=200.0)
    cv_d = P._geometric_layout([(old_det, old_img), (newest, new_img)], px_per_rad=200.0)
    assert cv_e is not None and cv_d is not None
    # the detection frame holds brighter than an equally-aged empty
    assert _green(cv_d, 0, 200) > _green(cv_e, 0, 200)
    assert _green(cv_d, 0, 200) == int(255 * P._alpha_for(30.0, True, 20.0))


def test_fade_is_relative_to_newest_frame_not_walltime(monkeypatch):
    """Shifting every frame's ts by a constant leaves the composite identical:
    the fade is measured against the newest frame in the set, so a fixed gallery
    renders deterministically (the route's newest-id cache stays valid)."""
    monkeypatch.setenv("REACHY_GUARD_PANO_FADE_S", "20")
    img = np.full((120, 200, 3), GREEN, dtype=np.uint8)

    def render(base):
        reps = [
            P.PanoramaFrame("old", 1.0, False, {"ts": base + 0.0}),
            P.PanoramaFrame("new", 0.0, False, {"ts": base + 30.0}),
        ]
        return P._geometric_layout([(reps[0], img.copy()), (reps[1], img.copy())],
                                   px_per_rad=200.0)

    a = render(100.0)
    b = render(1_000_000.0)   # same deltas, far-future wall-clock
    assert a is not None and b is not None
    assert np.array_equal(a, b)
