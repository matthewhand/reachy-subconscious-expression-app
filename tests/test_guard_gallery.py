"""Guard-mode photo gallery — offline unit tests.

Pure filesystem behaviour against a ``tmp_path`` root: persistence + sidecar
metadata, newest-first listing, detection annotation, oldest-first retention by
count AND bytes, and path-traversal-safe reads. No robot / no real tmpfs.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.guard import settings as guard_settings
from reachy_subconscious_expression_app.guard.gallery import GuardGallery


@pytest.fixture(autouse=True)
def _isolate_guard_settings(tmp_path, monkeypatch):
    """save() now consults guard.settings for the rotate-unidentified flag.
    Point it at a per-test (nonexistent) file so every test reads the clean
    default (rotate ON) without touching the operator's real settings."""
    monkeypatch.setattr(
        guard_settings, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    monkeypatch.delenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", raising=False)


def _jpg(n: int = 64, fill: bytes = b"\xff") -> bytes:
    """A throwaway 'jpeg' blob of a given size (content is irrelevant here)."""
    return b"\xff\xd8" + fill * n + b"\xff\xd9"


def _gallery(tmp_path, **kw) -> GuardGallery:
    return GuardGallery(tmp_path / "gallery", **kw)


def test_save_writes_image_and_sidecar(tmp_path):
    g = _gallery(tmp_path)
    g.new_session(1000.0)
    eid = g.save(_jpg(), ts=1000.5, body_yaw=0.3, head_hint="level")

    assert eid is not None
    assert (g.root / f"{eid}.jpg").exists()
    meta = json.loads((g.root / f"{eid}.json").read_text())
    assert meta["id"] == eid
    assert meta["ts"] == 1000.5
    assert meta["body_yaw"] == 0.3
    assert meta["head_hint"] == "level"
    assert meta["session"] == "sess-1000"
    assert meta["detections"] == []


def test_empty_bytes_is_noop(tmp_path):
    g = _gallery(tmp_path)
    assert g.save(b"", ts=1.0) is None
    assert g.count() == 0


def test_list_entries_newest_first(tmp_path):
    g = _gallery(tmp_path)
    g.save(_jpg(), ts=10.0, body_yaw=0.0)
    g.save(_jpg(), ts=30.0, body_yaw=0.6)
    g.save(_jpg(), ts=20.0, body_yaw=-0.6)

    ts_order = [m["ts"] for m in g.list_entries()]
    assert ts_order == [30.0, 20.0, 10.0]


def test_annotate_attaches_detections(tmp_path):
    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=5.0)
    dets = [{"label": "person", "confidence": 0.9, "bbox": [1, 2, 3, 4], "source": "yolo"}]

    assert g.annotate(eid, dets) is True
    meta = json.loads((g.root / f"{eid}.json").read_text())
    assert meta["detections"] == dets


def test_annotate_rejects_bad_id(tmp_path):
    g = _gallery(tmp_path)
    assert g.annotate("../etc/passwd", [{"label": "x"}]) is False
    assert g.annotate("not-an-id", []) is False


def test_retention_by_count_prunes_oldest(tmp_path):
    g = _gallery(tmp_path, max_items=3, max_bytes=10**9)
    ids = [g.save(_jpg(), ts=float(i)) for i in range(6)]

    assert g.count() == 3
    kept = {m["id"] for m in g.list_entries()}
    # Newest 3 kept, oldest 3 pruned.
    assert kept == set(ids[3:])
    for old in ids[:3]:
        assert not (g.root / f"{old}.jpg").exists()
        assert not (g.root / f"{old}.json").exists()


def test_retention_by_bytes_prunes_oldest(tmp_path):
    # Each image ~1KB; cap at ~2.5KB so only the two newest survive.
    big = _jpg(1000)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=2500)
    ids = [g.save(big, ts=float(i)) for i in range(5)]

    kept = {m["id"] for m in g.list_entries()}
    assert ids[-1] in kept and ids[-2] in kept
    assert ids[0] not in kept


def test_read_image_roundtrip_and_traversal_guard(tmp_path):
    g = _gallery(tmp_path)
    blob = _jpg(128, fill=b"\xab")
    eid = g.save(blob, ts=7.0)

    assert g.read_image(eid) == blob
    # Hostile ids must not escape the gallery root.
    assert g.read_image("../../etc/passwd") is None
    assert g.read_image("0000000000000-9999") is None  # well-formed but absent


def test_corrupt_sidecar_skipped_in_listing(tmp_path):
    g = _gallery(tmp_path)
    good = g.save(_jpg(), ts=1.0)
    (g.root / "9999999999999-0001.json").write_text("{not json")

    entries = g.list_entries()
    assert [m["id"] for m in entries] == [good]


def test_new_session_tags_subsequent_saves(tmp_path):
    g = _gallery(tmp_path)
    g.new_session(2000.0)
    e1 = g.save(_jpg(), ts=2000.1)
    g.new_session(3000.0)
    e2 = g.save(_jpg(), ts=3000.1)

    by_id = {m["id"]: m for m in g.list_entries()}
    assert by_id[e1]["session"] == "sess-2000"
    assert by_id[e2]["session"] == "sess-3000"


def test_prune_keeps_labelled_and_newest_over_unlabelled(tmp_path):
    """Retention evicts an UNLABELLED frame before a labelled one, and never the
    newest (annotate-pending) frame — a frame that captured something is kept in
    preference to plain background frames."""
    g = _gallery(tmp_path, max_items=2, max_bytes=10**9)
    a = g.save(_jpg(), ts=0.0)                       # oldest
    g.annotate(a, [{"label": "person", "confidence": 0.9}])  # ...but labelled
    b = g.save(_jpg(), ts=1.0)                       # unlabelled
    c = g.save(_jpg(), ts=2.0)                       # newest (exempt)
    # 3 saved, cap 2 -> exactly one eviction: the unlabelled oldest (b), NOT the
    # labelled a, NOT the newest c.
    kept = {m["id"] for m in g.list_entries()}
    assert g.count() == 2
    assert a in kept and c in kept
    assert b not in kept


def test_prune_all_unlabelled_still_oldest_first(tmp_path):
    """With nothing labelled, retention is the plain oldest-first it always was."""
    g = _gallery(tmp_path, max_items=3, max_bytes=10**9)
    ids = [g.save(_jpg(), ts=float(i)) for i in range(6)]
    kept = {m["id"] for m in g.list_entries()}
    assert g.count() == 3
    assert kept == set(ids[-3:])                     # newest three


def test_prune_unidentified_keeps_recent_and_labelled(tmp_path):
    """Rotation drops UNLABELLED frames but keeps the newest ``keep_recent`` and
    any labelled frame regardless of age."""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [g.save(_jpg(), ts=float(i)) for i in range(5)]   # 0..4 oldest..newest
    g.annotate(ids[0], [{"label": "person", "confidence": 0.9}])  # old but labelled
    removed = g.prune_unidentified(keep_recent=2)
    # newest 2 (ids[3], ids[4]) exempt; ids[0] labelled -> kept;
    # ids[1], ids[2] unlabelled + older -> removed.
    assert removed == 2
    kept = {m["id"] for m in g.list_entries()}
    assert kept == {ids[0], ids[3], ids[4]}


def test_prune_unidentified_noop_when_within_recent(tmp_path):
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    [g.save(_jpg(), ts=float(i)) for i in range(3)]
    assert g.prune_unidentified(keep_recent=5) == 0       # 3 <= 5 -> nothing
    assert g.count() == 3


def test_prune_unidentified_keep_recent_zero_removes_all_unlabelled(tmp_path):
    """``keep_recent=0`` means NO recency exemption: every unlabelled frame is
    rotated out (including the newest), while labelled frames stay put."""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [g.save(_jpg(), ts=float(i)) for i in range(4)]   # 0..3 oldest..newest
    g.annotate(ids[1], [{"label": "person", "confidence": 0.9}])  # only labelled one
    removed = g.prune_unidentified(keep_recent=0)
    assert removed == 3                                   # all unlabelled gone
    kept = {m["id"] for m in g.list_entries()}
    assert kept == {ids[1]}                               # labelled survives alone
    assert ids[-1] not in kept                            # even the newest went


def test_save_survives_broken_rotate_setting(tmp_path, monkeypatch):
    """_maybe_rotate_unidentified is best-effort: if the guard.settings read
    blows up, save() must still persist the frame and return its id."""
    def _boom():
        raise RuntimeError("settings read blew up")

    monkeypatch.setattr(guard_settings, "gallery_rotate_unidentified", _boom)
    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=1.0)
    assert eid is not None
    assert (g.root / f"{eid}.jpg").exists()
    assert g.count() == 1


def test_save_auto_rotates_unidentified_when_enabled(tmp_path, monkeypatch):
    """With the setting ON (the default), each save rotates out unlabelled frames
    older than the recent-keep window (5)."""
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "on")
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [g.save(_jpg(), ts=float(i)) for i in range(7)]  # 0..6
    kept = {m["id"] for m in g.list_entries()}
    assert kept == set(ids[-5:])                          # newest 5 only
    assert ids[0] not in kept and ids[1] not in kept


def test_save_does_not_rotate_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "off")
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    [g.save(_jpg(), ts=float(i)) for i in range(7)]
    assert g.count() == 7                                  # nothing rotated


def test_list_entries_pagination(tmp_path):
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    for i in range(5):
        g.save(_jpg(), ts=float(i))                  # ts 0..4
    # newest-first
    assert [m["ts"] for m in g.list_entries()] == [4, 3, 2, 1, 0]
    assert [m["ts"] for m in g.list_entries(offset=0, limit=2)] == [4, 3]
    assert [m["ts"] for m in g.list_entries(offset=2, limit=2)] == [2, 1]
    assert [m["ts"] for m in g.list_entries(offset=4, limit=2)] == [0]
    assert g.list_entries(offset=10, limit=2) == []
