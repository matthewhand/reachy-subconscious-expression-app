"""Guard-mode tiered vision detector — offline unit tests.

These tests MUST NOT require the real YOLO weights download. The Haar pass
runs on synthetic frames; the YOLO stage is injected as a fake via the
``yolo_loader`` constructor arg.
"""

from __future__ import annotations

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
    yolo_box = Detection("person", 0.9, (100, 100, 50, 120), "yolo")
    det = TieredDetector(yolo_loader=_fake_yolo([yolo_box]))

    # Force a Haar hit that overlaps the YOLO person box.
    monkeypatch.setattr(
        det,
        "_haar_pass",
        lambda frame: [Detection("face", 0.5, (105, 100, 45, 110), "haar")],
    )

    out = det.detect(_blank_frame())
    # YOLO ran because Haar found a candidate; the overlapping coarse Haar hit
    # is deduped in favour of the precise YOLO 'person'.
    assert [d.source for d in out] == ["yolo"]
    assert out[0].label == "person"


def test_deep_scan_forced_by_cadence_without_haar_hit():
    yolo_box = Detection("dog", 0.8, (10, 10, 40, 40), "yolo")
    det = TieredDetector(yolo_loader=_fake_yolo([yolo_box]))
    # No Haar hit on a blank frame, but caller asks for a deep scan.
    out = det.detect(_blank_frame(), deep_scan=True)
    assert len(out) == 1
    assert out[0].label == "dog"
    assert out[0].source == "yolo"


def test_no_deep_scan_when_no_haar_hit_and_no_cadence():
    # The fake yolo would return a box, but it must NOT be called: no Haar hit
    # and deep_scan=False -> Haar-only result (empty here).
    called = {"n": 0}

    def loader():
        def infer(frame):
            called["n"] += 1
            return [Detection("dog", 0.8, (0, 0, 1, 1), "yolo")]

        return infer

    det = TieredDetector(yolo_loader=loader)
    out = det.detect(_blank_frame(), deep_scan=False)
    assert out == []
    assert called["n"] == 0


def test_dedupe_keeps_yolo_drops_overlapping_haar():
    yolo = [Detection("person", 0.9, (100, 100, 50, 100), "yolo")]
    det = TieredDetector(yolo_loader=_fake_yolo(yolo))
    # haar overlaps the yolo box heavily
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
