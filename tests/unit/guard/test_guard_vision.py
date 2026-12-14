"""Guard-mode tiered vision detector — offline unit tests.

These tests MUST NOT require the real YOLO weights download. The Haar pass
runs on synthetic frames; the YOLO stage is injected as a fake via the
``yolo_loader`` constructor arg.
"""

from __future__ import annotations

import sys
import types

import numpy as np

from reachy_subconscious_expression_app.guard import vision
from reachy_subconscious_expression_app.guard.vision import (
    Detection,
    TieredDetector,
    summarise,
)


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


def _fake_yolo(boxes: list[Detection]):
    """Build a yolo_loader that returns an inference fn yielding `boxes`."""

    def loader():
        def infer(frame_bgr):
            return list(boxes)

        return infer

    return loader


def _raising_loader():
    def loader():
        raise RuntimeError("offline / disk full")

    return loader


def _blank_frame(w: int = 640, h: int = 480) -> np.ndarray:
    return np.zeros((h, w, 3), dtype=np.uint8)


# ---------------------------------------------------------------------------
# Haar fast pass
# ---------------------------------------------------------------------------


def test_haar_pass_on_blank_frame_returns_list_no_raise():
    det = TieredDetector(yolo_loader=_fake_yolo([]))
    out = det.detect(_blank_frame())
    assert isinstance(out, list)
    # A blank frame should yield no Haar hits, so no deep pass either.
    assert out == []


def test_detect_handles_empty_frame_gracefully():
    det = TieredDetector(yolo_loader=_fake_yolo([]))
    assert det.detect(None) == []
    assert det.detect(np.zeros((0, 0, 3), dtype=np.uint8)) == []


def test_haar_bbox_scaled_back_to_original_resolution(monkeypatch):
    # Inject a fake cascade so we control the small-frame hit, then assert the
    # detector scales the bbox back to the original frame coordinates.
    det = TieredDetector(yolo_loader=_fake_yolo([]), haar_scale_width=320)

    class _FakeCascade:
        def detectMultiScale(self, gray, **kw):
            # one box at the small-frame scale (width 320)
            return [(10, 20, 30, 40)]

    det._cascades = [(_FakeCascade(), "face")]  # type: ignore[attr-defined]

    frame = _blank_frame(w=640, h=480)  # original is 2x the small width
    out = det.detect(frame, deep_scan=False)
    assert len(out) == 1
    d = out[0]
    assert d.source == "haar"
    # scale factor original/small = 640/320 = 2 -> bbox doubled
    assert d.bbox == (20, 40, 60, 80)


# ---------------------------------------------------------------------------
# Tiered logic: deep scan triggers, dedupe, degrade
# ---------------------------------------------------------------------------


def test_deep_scan_triggers_on_haar_hit(monkeypatch):
    from unittest.mock import MagicMock, patch
    yolo_box = Detection("person", 0.9, (100, 100, 50, 120), "yolo")
    fake_clf = MagicMock()
    fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), \
         patch("cv2.data.haarcascades", "/nonexistent/", create=True):
        det = TieredDetector(yolo_loader=_fake_yolo([yolo_box]))

        # Force a Haar hit that overlaps the YOLO person box.
        monkeypatch.setattr(
            det,
            "_haar_pass",
            lambda frame: [Detection("face", 0.5, (105, 100, 45, 110), "haar")],
        )

        out = det.detect(_blank_frame())
    # YOLO ran because Haar found a candidate. For 'face' label we keep the
    # haar hit (special case in _merge) so has_face/pitch vector can be shown;
    # non-face overlapping haar are dropped.
    sources = [d.source for d in out]
    labels = [d.label for d in out]
    assert "yolo" in sources
    assert "person" in labels
    # face kept on overlap (for webui person/face vectors)
    assert "haar" in sources
    assert "face" in labels


def test_deep_scan_forced_by_cadence_without_haar_hit():
    from unittest.mock import MagicMock, patch
    yolo_box = Detection("dog", 0.8, (10, 10, 40, 40), "yolo")
    fake_clf = MagicMock()
    fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), \
         patch("cv2.data.haarcascades", "/nonexistent/", create=True):
        det = TieredDetector(yolo_loader=_fake_yolo([yolo_box]))
        # No Haar hit on a blank frame, but caller asks for a deep scan.
        out = det.detect(_blank_frame(), deep_scan=True)
    assert len(out) == 1
    assert out[0].label == "dog"
    assert out[0].source == "yolo"


def test_no_deep_scan_when_no_haar_hit_and_no_cadence():
    from unittest.mock import MagicMock, patch
    # The fake yolo would return a box, but it must NOT be called: no Haar hit
    # and deep_scan=False -> Haar-only result (empty here).
    called = {"n": 0}

    def loader():
        def infer(frame):
            called["n"] += 1
            return [Detection("dog", 0.8, (0, 0, 1, 1), "yolo")]

        return infer

    fake_clf = MagicMock()
    fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), \
         patch("cv2.data.haarcascades", "/nonexistent/", create=True):
        det = TieredDetector(yolo_loader=loader)
        out = det.detect(_blank_frame(), deep_scan=False)
    assert out == []
    assert called["n"] == 0


def test_dedupe_keeps_yolo_drops_overlapping_haar():
    from unittest.mock import MagicMock, patch
    yolo = [Detection("person", 0.9, (100, 100, 50, 100), "yolo")]
    fake_clf = MagicMock()
    fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), \
         patch("cv2.data.haarcascades", "/nonexistent/", create=True):
        _det = TieredDetector(yolo_loader=_fake_yolo(yolo))
    # haar overlaps the yolo box heavily (body, not face -> dropped)
    det_haar = [Detection("body", 0.5, (102, 100, 48, 98), "haar")]
    merged = vision._merge(det_haar, yolo)
    assert len(merged) == 1
    assert merged[0].source == "yolo"


def test_dedupe_keeps_nonoverlapping_haar():
    yolo = [Detection("person", 0.9, (0, 0, 20, 20), "yolo")]
    haar = [Detection("cat", 0.5, (300, 300, 20, 20), "haar")]
    merged = vision._merge(haar, yolo)
    labels = sorted(d.label for d in merged)
    assert labels == ["cat", "person"]


def test_merge_keeps_haar_face_on_yolo_person_overlap():
    """Post-merge keeps explicit haar 'face' even on overlap with yolo 'person' (for has_face + pitch vector)."""
    yolo = [Detection("person", 0.9, (100, 100, 80, 120), "yolo")]
    haar = [Detection("face", 0.6, (105, 105, 40, 50), "haar")]
    merged = vision._merge(haar, yolo)
    labels = [d.label for d in merged]
    assert "person" in labels
    assert "face" in labels  # kept special case
    assert len(merged) == 2


def test_yolo_filters_uninteresting_coco_classes():
    yolo = [
        Detection("person", 0.9, (0, 0, 10, 10), "yolo"),
        Detection("remote", 0.95, (50, 50, 5, 5), "yolo"),  # not interesting
        Detection("dog", 0.2, (80, 80, 10, 10), "yolo"),  # below min conf
    ]
    det = TieredDetector(yolo_loader=_fake_yolo(yolo), yolo_min_confidence=0.35)
    out = det.detect(_blank_frame(), deep_scan=True)
    assert [d.label for d in out] == ["person"]


def test_graceful_degrade_when_yolo_loader_raises():
    det = TieredDetector(yolo_loader=_raising_loader())
    # Force a Haar hit so a deep scan is attempted (and fails to load).
    det._haar_pass = lambda frame: [  # type: ignore[assignment]
        Detection("face", 0.5, (10, 10, 20, 20), "haar")
    ]
    out = det.detect(_blank_frame())
    # Falls back to Haar-only, never raises.
    assert [d.source for d in out] == ["haar"]


def test_graceful_degrade_caches_failure_no_retry():
    calls = {"n": 0}

    def loader():
        calls["n"] += 1
        raise RuntimeError("disk full")

    det = TieredDetector(yolo_loader=loader)
    det._haar_pass = lambda frame: [  # type: ignore[assignment]
        Detection("face", 0.5, (10, 10, 20, 20), "haar")
    ]
    det.detect(_blank_frame())
    det.detect(_blank_frame())
    # Loader attempted once; failure is cached so we don't re-try every frame.
    assert calls["n"] == 1


def test_graceful_degrade_when_inference_raises():
    def loader():
        def infer(frame):
            raise RuntimeError("inference boom")

        return infer

    det = TieredDetector(yolo_loader=loader)
    det._haar_pass = lambda frame: [  # type: ignore[assignment]
        Detection("body", 0.5, (10, 10, 20, 20), "haar")
    ]
    out = det.detect(_blank_frame())
    assert [d.source for d in out] == ["haar"]


def test_yolo_loaded_only_once_across_calls():
    calls = {"n": 0}
    box = Detection("person", 0.9, (0, 0, 10, 10), "yolo")

    def loader():
        calls["n"] += 1

        def infer(frame):
            return [box]

        return infer

    det = TieredDetector(yolo_loader=loader)
    det.detect(_blank_frame(), deep_scan=True)
    det.detect(_blank_frame(), deep_scan=True)
    assert calls["n"] == 1


# ---------------------------------------------------------------------------
# Spoken-phrase summariser: 0 / 1 / many
# ---------------------------------------------------------------------------


def test_summarise_empty():
    assert summarise([]) == "I don't see anyone."


def test_summarise_single_person():
    out = summarise([Detection("person", 0.9, (0, 0, 1, 1), "yolo")])
    assert out == "I see a person."


def test_summarise_haar_face_humanised_to_person():
    out = summarise([Detection("face", 0.5, (0, 0, 1, 1), "haar")])
    assert out == "I see a person."


def test_summarise_person_and_dog():
    out = summarise(
        [
            Detection("person", 0.9, (0, 0, 1, 1), "yolo"),
            Detection("dog", 0.8, (5, 5, 1, 1), "yolo"),
        ]
    )
    assert out == "I see a person and a dog."


def test_summarise_pluralises_and_orders_people_first():
    out = summarise(
        [
            Detection("dog", 0.8, (0, 0, 1, 1), "yolo"),
            Detection("person", 0.9, (5, 5, 1, 1), "yolo"),
            Detection("person", 0.9, (9, 9, 1, 1), "yolo"),
        ]
    )
    assert out == "I see two people and a dog."


def test_summarise_three_items_uses_oxford_comma():
    out = summarise(
        [
            Detection("person", 0.9, (0, 0, 1, 1), "yolo"),
            Detection("dog", 0.8, (5, 5, 1, 1), "yolo"),
            Detection("cat", 0.8, (9, 9, 1, 1), "yolo"),
        ]
    )
    assert out == "I see a person, a cat, and a dog."


def test_summarise_uses_an_for_vowel_initial_label():
    out = summarise([Detection("elephant", 0.8, (0, 0, 1, 1), "yolo")])
    assert out == "I see an elephant."


# ---------------------------------------------------------------------------
# Real Haar cascades actually load (no network) — sanity that defaults work.
# ---------------------------------------------------------------------------


def test_default_cascades_load_from_cv2_data():
    det = TieredDetector(yolo_loader=_fake_yolo([]))
    # At least one of the bundled cascades should have loaded.
    assert len(det._cascades) >= 1


# ---------------------------------------------------------------------------
# YOLO weights resolution (bug15) — must NOT resolve a bare name against CWD.
#
# These tests run fully offline and do NOT import ultralytics. They patch the
# module's env var + known-location list (or inject a fake ``ultralytics``
# module) so we exercise the path-resolution logic, not the real model.
# ---------------------------------------------------------------------------


def test_resolve_yolo_weights_prefers_env_when_file_exists(tmp_path, monkeypatch):
    weights = tmp_path / "custom-yolo.pt"
    weights.write_bytes(b"fake-weights")
    monkeypatch.setenv("REACHY_YOLO_WEIGHTS", str(weights))
    # Known locations would also resolve, but env must win.
    other = tmp_path / "known.pt"
    other.write_bytes(b"x")
    monkeypatch.setattr(vision, "_YOLO_WEIGHTS_KNOWN_LOCATIONS", (other,))

    resolved = vision._resolve_yolo_weights()
    assert resolved == str(weights.resolve())
    # Absolute path, not the bare filename (the bug).
    assert resolved != "yolov8n.pt"
    assert vision.os.path.isabs(resolved)


def test_resolve_yolo_weights_env_expands_user(tmp_path, monkeypatch):
    # A ~-relative env value is expanded and resolved.
    home = tmp_path / "home"
    home.mkdir()
    weights = home / "yolov8n.pt"
    weights.write_bytes(b"w")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("REACHY_YOLO_WEIGHTS", "~/yolov8n.pt")
    monkeypatch.setattr(vision, "_YOLO_WEIGHTS_KNOWN_LOCATIONS", ())

    resolved = vision._resolve_yolo_weights()
    assert resolved == str(weights.resolve())


def test_resolve_yolo_weights_falls_through_when_env_missing_file(
    tmp_path, monkeypatch
):
    # Env set but pointing at a non-existent file -> ignore env, use a known
    # location that DOES exist.
    monkeypatch.setenv("REACHY_YOLO_WEIGHTS", str(tmp_path / "nope.pt"))
    known = tmp_path / "from-known.pt"
    known.write_bytes(b"w")
    monkeypatch.setattr(vision, "_YOLO_WEIGHTS_KNOWN_LOCATIONS", (known,))

    resolved = vision._resolve_yolo_weights()
    assert resolved == str(known.resolve())


def test_resolve_yolo_weights_uses_first_existing_known_location(
    tmp_path, monkeypatch
):
    monkeypatch.delenv("REACHY_YOLO_WEIGHTS", raising=False)
    missing = tmp_path / "missing.pt"  # does not exist
    present = tmp_path / "present.pt"
    present.write_bytes(b"w")
    later = tmp_path / "later.pt"
    later.write_bytes(b"w")
    # Order matters: first EXISTING one wins (missing is skipped, present beats
    # later).
    monkeypatch.setattr(
        vision, "_YOLO_WEIGHTS_KNOWN_LOCATIONS", (missing, present, later)
    )

    resolved = vision._resolve_yolo_weights()
    assert resolved == str(present.resolve())


def test_resolve_yolo_weights_falls_back_to_bare_name_when_none_exist(
    tmp_path, monkeypatch
):
    # Nothing on disk anywhere -> bare name (preserves online download path).
    monkeypatch.delenv("REACHY_YOLO_WEIGHTS", raising=False)
    monkeypatch.setattr(
        vision,
        "_YOLO_WEIGHTS_KNOWN_LOCATIONS",
        (tmp_path / "a.pt", tmp_path / "b.pt"),
    )

    resolved = vision._resolve_yolo_weights()
    assert resolved == "yolov8n.pt"
    assert resolved == vision._YOLO_WEIGHTS_NAME


def test_default_loader_passes_resolved_absolute_path_to_yolo(
    tmp_path, monkeypatch
):
    """The REAL loader must hand YOLO() the resolved absolute path, not the
    bare filename. This is the regression guard for bug15: on pre-fix code the
    loader did ``YOLO("yolov8n.pt")`` (bare -> CWD-relative -> download).

    We inject a fake ``ultralytics`` module so no real model/weights are
    touched and assert on the path the constructor received.
    """
    weights = tmp_path / "yolov8n.pt"
    weights.write_bytes(b"fake-weights")
    monkeypatch.setenv("REACHY_YOLO_WEIGHTS", str(weights))

    captured: dict[str, object] = {}

    class _FakeYOLO:
        def __init__(self, path):
            captured["path"] = path

        def __call__(self, frame_bgr, verbose=False):  # pragma: no cover
            return []

    fake_mod = types.ModuleType("ultralytics")
    fake_mod.YOLO = _FakeYOLO  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "ultralytics", fake_mod)

    infer = vision._default_yolo_loader()
    assert callable(infer)
    # The load-bearing assertion: an ABSOLUTE existing path, not the bare name.
    assert captured["path"] == str(weights.resolve())
    assert captured["path"] != "yolov8n.pt"
    assert vision.os.path.isabs(captured["path"])  # type: ignore[arg-type]


# --- #307: per-label confidence floor --------------------------------------


def test_gate_min_confidence_default_zero(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_MIN_CONF", raising=False)
    assert vision.gate_min_confidence() == 0.0


def test_gate_min_confidence_env(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_MIN_CONF", "0.5")
    assert vision.gate_min_confidence() == 0.5
    monkeypatch.setenv("REACHY_GUARD_MIN_CONF", "junk")
    assert vision.gate_min_confidence() == 0.0


def test_meets_confidence_floor():
    d = Detection("person", 0.4, (0, 0, 1, 1), "yolo")
    assert vision.meets_confidence(d, 0.3) is True
    assert vision.meets_confidence(d, 0.5) is False


def test_deep_pass_candidate_respects_floor(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_MIN_CONF", "0.5")
    low = Detection("person", 0.4, (0, 0, 1, 1), "yolo")
    high = Detection("person", 0.9, (0, 0, 1, 1), "yolo")
    assert vision.is_deep_pass_candidate([low]) is False
    assert vision.is_deep_pass_candidate([high]) is True


def test_deep_pass_candidate_default_no_floor(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_MIN_CONF", raising=False)
    low = Detection("person", 0.1, (0, 0, 1, 1), "yolo")
    assert vision.is_deep_pass_candidate([low]) is True
