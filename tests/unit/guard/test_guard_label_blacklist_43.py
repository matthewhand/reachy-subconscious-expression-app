"""Issue #43 — blacklist is alert/track only; gallery and face-pitch keep the box.

TDD: these fail on master (filter-before-annotate + default includes face).
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.guard import settings as guard_settings
from reachy_subconscious_expression_app.guard.gallery import GuardGallery, has_detection
from reachy_subconscious_expression_app.guardian.orchestrator import (
    _annotate_then_filter_detections,
    _compute_person_offsets,
    _filter_alert_detections,
    _guard_label_blacklist,
)
from reachy_subconscious_expression_app.webui import server


@pytest.fixture(autouse=True)
def _isolate_guard_settings(tmp_path, monkeypatch):
    monkeypatch.setattr(
        guard_settings, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    monkeypatch.delenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", raising=False)

ORCH = (
    Path(__file__).resolve().parents[3]
    / "reachy_subconscious_expression_app" / "guardian" / "orchestrator.py"
)


def _det(label: str, bbox=(10, 20, 30, 40), confidence=0.9):
    return SimpleNamespace(
        label=label, confidence=confidence, bbox=bbox, source="yolo")


def _gallery(tmp_path) -> GuardGallery:
    return GuardGallery(tmp_path / "gallery")


def test_default_blacklist_is_cat_not_face(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    assert _guard_label_blacklist() == frozenset({"cat"})
    assert "face" not in _guard_label_blacklist()


def test_blacklisted_cat_is_written_to_gallery(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    g = _gallery(tmp_path)
    eid = g.save(b"\xff\xd8" + b"\xff" * 32 + b"\xff\xd9", ts=1000.0)
    cat = _det("cat")
    alert = _annotate_then_filter_detections(
        [cat], gallery=g, eid=eid, blacklist=_guard_label_blacklist())
    meta = json.loads((g.root / f"{eid}.json").read_text())
    assert has_detection(meta) is True
    assert meta["detections"][0]["label"] == "cat"
    assert alert == []


def test_blacklisted_cat_does_not_announce_or_lock_on(monkeypatch):
    from tests.unit.guard.test_guard_patrol import FakeDetection, make_controller

    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    cat = FakeDetection("cat", 0.95)
    alert = _filter_alert_detections([cat], _guard_label_blacklist())
    ctrl, rec = make_controller(frames=[alert])
    ctrl.step()
    assert rec.announces == []
    assert rec.tracks == []
    assert ctrl.tracking is False


def test_face_pitch_selects_face_box_after_default_blacklist(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    person = _det("person", (100, 200, 80, 120))
    face = _det("face", (300, 40, 50, 60))
    alert = _filter_alert_detections(
        [person, face], _guard_label_blacklist())
    assert any(getattr(d, "label") == "face" for d in alert)
    _h, v = _compute_person_offsets(alert, 640, 480)
    _hf, v_face = _compute_person_offsets([face], 640, 480)
    assert v is not None and v == v_face
    assert v < 0


def test_face_survives_even_when_env_lists_it(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_LABEL_BLACKLIST", "cat, face")
    face = _det("face")
    alert = _filter_alert_detections([face], _guard_label_blacklist())
    assert [d.label for d in alert] == ["face"]


def test_guard_status_exposes_label_blacklist(monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.delenv("REACHY_GUARD_LABEL_BLACKLIST", raising=False)
    j = TestClient(server.app).get("/guard/status").json()
    assert j["label_blacklist"] == ["cat"]


def test_glance_shows_suppressed_labels():
    html = (
        Path(__file__).resolve().parents[3]
        / "reachy_subconscious_expression_app" / "webui" / "templates"
        / "glance.html"
    ).read_text(encoding="utf-8")
    js = (
        Path(__file__).resolve().parents[3]
        / "reachy_subconscious_expression_app" / "webui" / "static"
        / "glance_mode.js"
    ).read_text(encoding="utf-8")
    assert 'data-testid="guard-label-blacklist"' in html
    assert "labelBlacklist" in js
    assert "s.label_blacklist" in js


def test_detect_annotates_before_alert_filter():
    src = ORCH.read_text(encoding="utf-8")
    patrol_src = (ORCH.parent / "guard_patrol.py").read_text(encoding="utf-8")
    m = re.search(r"def _detect\(frame\):(.*)\n        def _center_on_target", patrol_src, re.S)
    assert m, "_detect missing"
    body = m.group(1)
    assert "_annotate_then_filter_detections" in body
    hm = re.search(
        r"def _annotate_then_filter_detections\((.*?)\n\ndef ", src, re.S)
    assert hm, "helper missing"
    hbody = hm.group(1)
    assert "gallery.annotate" in hbody
    assert "_filter_alert_detections" in hbody
    assert hbody.index("gallery.annotate") < hbody.index("_filter_alert_detections")
