"""Guard-mode photo gallery — offline unit tests.

Pure filesystem behaviour against a ``tmp_path`` root: persistence + sidecar
metadata, newest-first listing, detection annotation, detection-aware retention
by count AND bytes, and path-traversal-safe reads. No robot / no real tmpfs.

M100 — retention is detection-aware AND analysis-aware: a frame must have been
*analyzed* (the detector ruled on it via ``annotate`` / ``mark_analyzed`` /
``annotate_consensus``) before any prune pass may evict it; a freshly-saved
not-yet-analyzed frame is exempt so the analysis pipeline can still process it.
The ``_save_seen`` helper below saves a frame and marks it analyzed-with-no-
detection (the detector's "nothing here" verdict) — that is the evictable
no-detection state the count/byte/age passes act on.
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


def _save_seen(g: GuardGallery, blob: bytes, *, ts: float, **kw) -> str:
    """Save a frame and mark it analyzed-with-NO-detection (the detector's
    'nothing here' verdict). This is the evictable no-detection state the
    retention passes act on — a bare ``save`` leaves the frame not-yet-analyzed
    and thus exempt from pruning under M100."""
    eid = g.save(blob, ts=ts, **kw)
    g.mark_analyzed(eid)
    return eid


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
    # M100 — a fresh frame is unpinned and not-yet-analyzed.
    assert meta["pinned"] is False
    assert meta["analyzed"] is False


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
    # M100 — annotate marks the frame analyzed (the detector ruled on it).
    assert meta["analyzed"] is True


def test_annotate_empty_marks_analyzed_no_detection(tmp_path):
    """M100 — ``annotate(eid, [])`` is the detector recording 'nothing here':
    the frame becomes analyzed (so it's prunable) but carries no detection."""
    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=5.0)
    assert g.annotate(eid, []) is True
    meta = json.loads((g.root / f"{eid}.json").read_text())
    assert meta["detections"] == []
    assert meta["analyzed"] is True


def test_annotate_rejects_bad_id(tmp_path):
    g = _gallery(tmp_path)
    assert g.annotate("../etc/passwd", [{"label": "x"}]) is False
    assert g.annotate("not-an-id", []) is False


def test_retention_by_count_prunes_oldest(tmp_path):
    g = _gallery(tmp_path, max_items=3, max_bytes=10**9)
    ids = [_save_seen(g, _jpg(), ts=float(i)) for i in range(6)]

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
    ids = [_save_seen(g, big, ts=float(i)) for i in range(5)]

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
    """Retention evicts a NO-DETECTION frame before a detected one, and never the
    newest (annotate-pending) frame — a frame that captured something is kept in
    preference to plain background frames."""
    g = _gallery(tmp_path, max_items=2, max_bytes=10**9)
    a = g.save(_jpg(), ts=0.0)                       # oldest
    g.annotate(a, [{"label": "person", "confidence": 0.9}])  # ...but detected
    b = _save_seen(g, _jpg(), ts=1.0)                # analyzed, no detection
    c = g.save(_jpg(), ts=2.0)                       # newest (exempt)
    # 3 saved, cap 2 -> exactly one eviction: the no-detection oldest (b), NOT the
    # detected a, NOT the newest c.
    kept = {m["id"] for m in g.list_entries()}
    assert g.count() == 2
    assert a in kept and c in kept
    assert b not in kept


def test_prune_all_unlabelled_still_oldest_first(tmp_path):
    """With nothing detected (all analyzed), retention is plain oldest-first."""
    g = _gallery(tmp_path, max_items=3, max_bytes=10**9)
    ids = [_save_seen(g, _jpg(), ts=float(i)) for i in range(6)]
    kept = {m["id"] for m in g.list_entries()}
    assert g.count() == 3
    assert kept == set(ids[-3:])                     # newest three


def test_prune_unidentified_keeps_recent_and_labelled(tmp_path):
    """Rotation drops NO-DETECTION frames but keeps the newest ``keep_recent`` and
    any detected frame regardless of age."""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [_save_seen(g, _jpg(), ts=float(i)) for i in range(5)]  # 0..4 analyzed
    g.annotate(ids[0], [{"label": "person", "confidence": 0.9}])  # old but detected
    removed = g.prune_unidentified(keep_recent=2)
    # newest 2 (ids[3], ids[4]) exempt; ids[0] detected -> kept;
    # ids[1], ids[2] no-detection + older -> removed.
    assert removed == 2
    kept = {m["id"] for m in g.list_entries()}
    assert kept == {ids[0], ids[3], ids[4]}


def test_prune_unidentified_noop_when_within_recent(tmp_path):
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    [g.save(_jpg(), ts=float(i)) for i in range(3)]
    assert g.prune_unidentified(keep_recent=5) == 0       # 3 <= 5 -> nothing
    assert g.count() == 3


def test_prune_unidentified_keep_recent_zero_removes_all_unlabelled(tmp_path):
    """``keep_recent=0`` means NO recency exemption: every analyzed no-detection
    frame is rotated out (including the newest), while detected frames stay put."""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [_save_seen(g, _jpg(), ts=float(i)) for i in range(4)]  # 0..3 analyzed
    g.annotate(ids[1], [{"label": "person", "confidence": 0.9}])  # only detected one
    removed = g.prune_unidentified(keep_recent=0)
    assert removed == 3                                   # all no-detection gone
    kept = {m["id"] for m in g.list_entries()}
    assert kept == {ids[1]}                               # detected survives alone
    assert ids[-1] not in kept                            # even the newest went


def test_prune_unidentified_keeps_not_yet_analyzed(tmp_path):
    """M100 — a not-yet-analyzed frame is exempt from rotation even when old and
    past the recent window (the analysis pipeline must still get to process it)."""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    fresh = g.save(_jpg(), ts=0.0)                        # oldest, NOT analyzed
    [_save_seen(g, _jpg(), ts=float(i)) for i in range(1, 6)]  # analyzed no-det
    removed = g.prune_unidentified(keep_recent=0)
    kept = {m["id"] for m in g.list_entries()}
    assert fresh in kept                                  # never-delete class
    assert fresh not in [None]
    # The analyzed no-detection frames (everything but fresh) were rotated.
    assert removed == 5
    assert kept == {fresh}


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
    """With the setting ON (the default), each save rotates out analyzed
    no-detection frames older than the recent-keep window (5)."""
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "on")
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    ids = [_save_seen(g, _jpg(), ts=float(i)) for i in range(7)]  # 0..6 analyzed
    kept = {m["id"] for m in g.list_entries()}
    assert kept == set(ids[-5:])                          # newest 5 only
    assert ids[0] not in kept and ids[1] not in kept


def test_save_does_not_rotate_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "off")
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    [_save_seen(g, _jpg(), ts=float(i)) for i in range(7)]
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


def test_concurrent_pin_and_annotate_do_not_lose_updates(tmp_path):
    """Concurrency smoke for the _sidecar_lock: heavy concurrent pin +
    annotate_consensus churn on the SAME sidecar must not deadlock, error, or
    corrupt the file, and both writers' fields end up applied. (The lost-update
    race the lock actually fixes is cross-PROCESS — the GIL hides it in-thread —
    so the deterministic serialisation guarantee is pinned by
    test_sidecar_lock_serialises_writers below; this test guards against a
    deadlock/corruption regression in the lock itself.)"""
    import json
    import threading

    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=1.0, body_yaw=0.0)
    N = 200
    errors = []

    def annotator():
        try:
            for _ in range(N):
                g.annotate_consensus(eid, yolo_detections=[{"label": "person"}],
                                     llm_labels=["person"])
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    def pinner():
        try:
            for _ in range(N):
                g.pin(eid)
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    ta = threading.Thread(target=annotator)
    tb = threading.Thread(target=pinner)
    ta.start()
    tb.start()
    ta.join(15)
    tb.join(15)
    assert not errors, errors
    meta = json.loads((g.root / f"{eid}.json").read_text("utf-8"))
    assert meta.get("pinned") is True       # the pin was not clobbered
    assert meta.get("consensus")            # the consensus was not clobbered
    assert meta.get("analyzed") is True


def test_sidecar_lock_serialises_writers(tmp_path):
    """Deterministic guard for the fix: while one holder is inside the
    _sidecar_lock critical section, a second writer BLOCKS until release. This
    mutual exclusion is what stops the cross-process pin/annotate lost-update
    race (flock serialises across separate open-file-descriptions)."""
    import threading
    import time

    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=1.0)
    started = threading.Event()
    release = threading.Event()
    second_done = threading.Event()

    def holder():
        with g._sidecar_lock():
            started.set()
            release.wait(5)          # hold the lock until told to release

    h = threading.Thread(target=holder)
    h.start()
    assert started.wait(5)

    def second():
        g.pin(eid)                   # must block on the held lock
        second_done.set()

    s = threading.Thread(target=second)
    s.start()
    # While the lock is held, the second writer cannot complete. (Negative
    # assertion over a window — load only makes it more robust.)
    time.sleep(0.3)
    assert not second_done.is_set(), "second writer ran while the lock was held"

    release.set()                    # let the holder exit -> lock frees
    assert second_done.wait(5), "second writer never acquired the freed lock"
    h.join(5)
    s.join(5)
    import json
    assert json.loads((g.root / f"{eid}.json").read_text("utf-8")).get("pinned") is True


def test_save_json_failure_removes_orphan_jpg(tmp_path, monkeypatch):
    """If the sidecar json write fails after the jpg was written, the jpg must
    be cleaned up so _is_exempt(missing-sidecar) never leaves it immortal."""
    import reachy_subconscious_expression_app.guard.gallery as gal_mod

    call_count = {"n": 0}
    original_write = gal_mod.GuardGallery._atomic_write

    def patched_write(self, path, data):
        call_count["n"] += 1
        if call_count["n"] == 2 and str(path).endswith(".json"):
            raise OSError("simulated json write failure")
        original_write(self, path, data)

    monkeypatch.setattr(gal_mod.GuardGallery, "_atomic_write", patched_write)

    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=1.0)

    assert eid is None               # save signals failure
    jpgs = list(g.root.glob("*.jpg"))
    assert jpgs == []                # no orphan jpg left behind


def test_tmp_leftover_files_are_not_treated_as_entries(tmp_path):
    """A leftover .tmp-* atomic-write temp file (from a crash mid-write) must
    NOT be counted as a gallery entry. pathlib's glob('*.jpg') matches dotfiles,
    so the entry globs are filtered to _ID_RE stems."""
    g = _gallery(tmp_path)
    real = g.save(_jpg(), ts=1.0)
    # simulate crashed atomic-write leftovers (old-style suffix) + the lock file
    (g.root / ".tmp-abc123.jpg").write_bytes(b"x")
    (g.root / ".tmp-def456.json").write_text("{}")
    (g.root / ".sidecar.lock").write_text("")
    assert g.count() == 1                       # only the real entry counts
    ids = [e["id"] for e in g.list_entries(limit=50)]
    assert ids == [real]                        # no phantom entries
