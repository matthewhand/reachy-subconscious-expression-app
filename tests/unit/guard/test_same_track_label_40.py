"""Issue #40 — same_track_label must exist so lock-on centering can re-detect."""

from __future__ import annotations

from reachy_subconscious_expression_app.guard import patrol


def test_same_track_label_is_exported():
    assert callable(patrol.same_track_label)


def test_same_track_label_aliases_person_face_body():
    assert patrol.same_track_label("person", "face") is True
    assert patrol.same_track_label("face", "person") is True
    assert patrol.same_track_label("person", "body") is True
    assert patrol.same_track_label("body", "face") is True
    assert patrol.same_track_label("Person", "FACE") is True


def test_same_track_label_exact_match_and_rejects_cross_species():
    assert patrol.same_track_label("cat", "cat") is True
    assert patrol.same_track_label("cat", "dog") is False
    assert patrol.same_track_label("person", "cat") is False
    assert patrol.same_track_label("", "person") is False
    assert patrol.same_track_label("person", None) is False
