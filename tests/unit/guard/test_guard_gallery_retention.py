"""M100 — detection-aware gallery retention (age + disk + pin priority).

Offline unit tests against a ``tmp_path`` root with fake sidecars in varied
consensus / age / pin / analysis states and an INJECTED clock for the age pass.
Nothing here touches the live ``/tmp/reachy-guard-gallery`` or a robot.

Retention priority under test:
  * NEVER delete pinned OR not-yet-analyzed frames (any pass).
  * AGE pass deletes ONLY old no-detection frames.
  * DISK / COUNT passes evict no-detection-first, then detected, oldest-first.
  * consensus ``disputed`` counts as NO detection (the LLM overruled the box).
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.guard.gallery import (
    GuardGallery,
    compute_consensus,
    has_detection,
    is_analyzed,
    is_notify_worthy,
    notify_min_confidence,
)

from reachy_subconscious_expression_app.guard import settings as guard_settings


@pytest.fixture(autouse=True)
def _isolate_guard_settings(tmp_path, monkeypatch):
    """save() consults guard.settings for the rotate-unidentified flag; point it
    at a per-test (nonexistent) file and force rotate OFF so these retention
    tests exercise ONLY the M100 age/disk/count passes, not the legacy
    rotate-on-save nicety."""
    monkeypatch.setattr(
        guard_settings, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "off")


def _jpg(n: int = 64, fill: bytes = b"\xff") -> bytes:
    return b"\xff\xd8" + fill * n + b"\xff\xd9"


class _Clock:
    """A mutable injectable clock (epoch seconds)."""

    def __init__(self, t: float = 0.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _gallery(tmp_path, clock=None, **kw) -> GuardGallery:
    return GuardGallery(tmp_path / "gallery", now=clock, **kw)


def _seen(g: GuardGallery, *, ts: float, blob: bytes | None = None) -> str:
    """Analyzed, NO-detection frame (the detector ruled 'nothing here')."""
    eid = g.save(blob if blob is not None else _jpg(), ts=ts)
    g.mark_analyzed(eid)
    return eid


def _detected(g: GuardGallery, *, ts: float, label: str = "person") -> str:
    """Analyzed frame WITH a detection (preliminary consensus, no LLM yet)."""
    eid = g.save(_jpg(), ts=ts)
    g.annotate(eid, [{"label": label, "confidence": 0.9}])
    return eid


# ---------------------------------------------------------------------------
# A) HAS-DETECTION / IS-ANALYZED pure rules
# ---------------------------------------------------------------------------

def test_has_detection_rule():
    # Non-empty detections, not disputed -> has detection.
    assert has_detection({"detections": [{"label": "person"}]}) is True
    assert has_detection(
        {"detections": [{"label": "person"}], "consensus": "verified"}) is True
    assert has_detection(
        {"detections": [{"label": "person"}], "consensus": "preliminary"}) is True
    # Disputed -> treated as NO detection even with a box.
    assert has_detection(
        {"detections": [{"label": "person"}], "consensus": "disputed"}) is False
    # Empty detections -> no detection.
    assert has_detection({"detections": []}) is False
    assert has_detection({}) is False
    assert has_detection(None) is False


def test_notify_min_confidence_default_and_env(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_NOTIFY_MIN_CONF", raising=False)
    assert notify_min_confidence() == pytest.approx(0.70)
    monkeypatch.setenv("REACHY_GUARD_NOTIFY_MIN_CONF", "0.80")
    assert notify_min_confidence() == pytest.approx(0.80)
    monkeypatch.setenv("REACHY_GUARD_NOTIFY_MIN_CONF", "nope")
    assert notify_min_confidence() == pytest.approx(0.70)
    monkeypatch.setenv("REACHY_GUARD_NOTIFY_MIN_CONF", "0")
    assert notify_min_confidence() == pytest.approx(0.70)


def test_is_notify_worthy_rejects_low_confidence_yolo_only():
    # The live 2026-08-19 dog-on-blanket: 0.459 YOLO, no LLM. Gallery keeps
    # it (has_detection) but Slack must not fire.
    low = {"detections": [{"label": "dog", "confidence": 0.459, "source": "yolo"}],
           "consensus": "preliminary"}
    assert has_detection(low) is True
    assert is_notify_worthy(low) is False
    # Animals never notify, even above the confidence floor.
    assert is_notify_worthy(low, min_conf=0.45) is False


def test_is_notify_worthy_accepts_high_confidence_or_verified():
    high = {"detections": [{"label": "person", "confidence": 0.91, "source": "yolo"}]}
    assert is_notify_worthy(high) is True
    # LLM-verified indoor hit (weapon) notifies; a verified dog does not.
    verified = {
        "detections": [{"label": "holding_weapon", "source": "llm"}],
        "consensus": "verified",
    }
    assert is_notify_worthy(verified) is True
    assert is_notify_worthy({
        "detections": [{"label": "dog", "source": "llm"}],
        "consensus": "verified",
    }) is False
    # Missing confidence fails closed (do not Slack an unlabeled box).
    assert is_notify_worthy({"detections": [{"label": "person"}]}) is False
    assert is_notify_worthy(
        {"detections": [{"label": "person", "confidence": 0.9}],
         "consensus": "disputed"}) is False
    assert is_notify_worthy({}) is False
    assert is_notify_worthy({"detections": []}) is False
    # When the vision LLM is configured, only verified frames notify.
    hi = {"detections": [{"label": "person", "confidence": 0.91}]}
    assert is_notify_worthy(hi, require_verified=True) is False
    hi_ok = {**hi, "consensus": "verified"}
    assert is_notify_worthy(hi_ok, require_verified=True) is True


def test_is_analyzed_rule():
    # Explicit flag is authoritative.
    assert is_analyzed({"analyzed": True}) is True
    assert is_analyzed({"analyzed": False}) is False
    # Backward compat: a consensus field or non-empty detections => analyzed.
    assert is_analyzed({"consensus": "preliminary"}) is True
    assert is_analyzed({"detections": [{"label": "person"}]}) is True
    # Fresh save shape (no flag, empty detections, no consensus) => not analyzed.
    assert is_analyzed({"detections": []}) is False
    assert is_analyzed({}) is False
    assert is_analyzed(None) is False


# ---------------------------------------------------------------------------
# B) PIN / UNPIN roundtrip
# ---------------------------------------------------------------------------

def test_pin_unpin_roundtrip(tmp_path):
    g = _gallery(tmp_path)
    eid = g.save(_jpg(), ts=1.0)
    assert json.loads((g.root / f"{eid}.json").read_text())["pinned"] is False

    assert g.pin(eid) is True
    assert json.loads((g.root / f"{eid}.json").read_text())["pinned"] is True

    assert g.unpin(eid) is True
    assert json.loads((g.root / f"{eid}.json").read_text())["pinned"] is False


def test_pin_rejects_bad_id(tmp_path):
    g = _gallery(tmp_path)
    assert g.pin("../etc/passwd") is False
    assert g.unpin("not-an-id") is False
    assert g.mark_analyzed("nope") is False


def test_pinned_frame_never_count_evicted(tmp_path):
    """A pinned frame survives the COUNT cap even as the oldest no-detection
    frame; an unpinned no-detection frame goes in its place."""
    g = _gallery(tmp_path, max_items=2, max_bytes=10**9)
    pinned = _seen(g, ts=0.0)          # oldest, no detection
    g.pin(pinned)
    _seen(g, ts=1.0)                   # evictable no-detection
    newest = g.save(_jpg(), ts=2.0)    # newest (exempt anyway)
    kept = {m["id"] for m in g.list_entries()}
    # cap 2: the unpinned middle frame is evicted; pinned + newest survive
    # (count temporarily 2 -> over by the pinned exemption is honoured).
    assert pinned in kept
    assert newest in kept


def test_pinned_frame_never_age_evicted(tmp_path):
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=7, clock=clock)
    old_pinned = _seen(g, ts=0.0)      # ancient, no detection, but PINNED
    g.pin(old_pinned)
    old_plain = _seen(g, ts=10.0)      # ancient, no detection, unpinned
    clock.t = 100 * 86400.0            # 100 days later
    removed = g._age_pass()
    kept = {m["id"] for m in g.list_entries()}
    assert removed == 1
    assert old_pinned in kept          # pinned exempt
    assert old_plain not in kept       # plain old no-detection dropped


# ---------------------------------------------------------------------------
# C) NOT-YET-ANALYZED never deleted
# ---------------------------------------------------------------------------

def test_not_yet_analyzed_never_count_evicted(tmp_path):
    """A fresh (not-yet-analyzed) frame survives the count cap so the analysis
    pipeline can still process it; analyzed no-detection frames go first."""
    g = _gallery(tmp_path, max_items=1, max_bytes=10**9)
    fresh = g.save(_jpg(), ts=0.0)     # oldest, NOT analyzed
    _seen(g, ts=1.0)                   # analyzed no-detection
    newest = g.save(_jpg(), ts=2.0)    # newest, also not-yet-analyzed (exempt)
    kept = {m["id"] for m in g.list_entries()}
    assert fresh in kept               # never-delete: not yet analyzed
    assert newest in kept


def test_not_yet_analyzed_never_age_evicted(tmp_path):
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=1, clock=clock)
    fresh_old = g.save(_jpg(), ts=0.0)  # ancient but NOT analyzed
    clock.t = 100 * 86400.0
    removed = g._age_pass()
    assert removed == 0
    assert fresh_old in {m["id"] for m in g.list_entries()}


# ---------------------------------------------------------------------------
# D) AGE pass
# ---------------------------------------------------------------------------

def test_age_pass_deletes_only_old_no_detection(tmp_path):
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=7, clock=clock)
    old_empty = _seen(g, ts=0.0)              # day 0, no detection -> DELETE
    old_detected = _detected(g, ts=1.0)       # day 0, detected -> keep
    clock.t = 28 * 86400.0
    recent_empty = _seen(g, ts=clock.t)       # day 28, no detection -> keep
    clock.t = 30 * 86400.0                    # now day 30 -> cutoff day 23
    removed = g._age_pass()
    kept = {m["id"] for m in g.list_entries()}
    assert removed == 1
    assert old_empty not in kept
    assert old_detected in kept
    assert recent_empty in kept


def test_age_pass_disabled_when_max_age_zero(tmp_path):
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=0, clock=clock)
    old_empty = _seen(g, ts=0.0)
    clock.t = 9999 * 86400.0
    assert g._age_pass() == 0
    assert old_empty in {m["id"] for m in g.list_entries()}


def test_age_pass_disputed_counts_as_no_detection(tmp_path):
    """A frame the LLM DISPUTED is treated as no-detection by the age pass and
    is dropped once old, while a verified frame of the same age survives."""
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=7, clock=clock)
    disputed = g.save(_jpg(), ts=0.0)
    g.annotate_consensus(disputed, yolo_detections=[{"label": "person"}],
                         llm_labels=["dog"])      # no overlap -> disputed
    verified = g.save(_jpg(), ts=1.0)
    g.annotate_consensus(verified, yolo_detections=[{"label": "person"}],
                         llm_labels=["person"])   # overlap -> verified
    clock.t = 30 * 86400.0
    removed = g._age_pass()
    kept = {m["id"] for m in g.list_entries(show_unconfirmed=True)}
    assert removed == 1
    assert disputed not in kept
    assert verified in kept


# ---------------------------------------------------------------------------
# E) DISK pass — no-detection first, then detected, never pinned/unanalyzed
# ---------------------------------------------------------------------------

def test_disk_pass_evicts_no_detection_before_detected(tmp_path):
    """Over the byte budget: no-detection frames are evicted first; a detected
    frame is only evicted if STILL over budget after they're gone."""
    big = _jpg(1000)  # ~1KB each
    # Budget ~2.5KB. Save: detected(old) + 3 no-detection. The 3 no-detection
    # go first; detected stays as long as budget allows.
    g = _gallery(tmp_path, max_items=10**6, max_bytes=2500)
    detected_old = g.save(big, ts=0.0)
    g.annotate(detected_old, [{"label": "person"}])
    e1 = _seen(g, ts=1.0, blob=big)
    e2 = _seen(g, ts=2.0, blob=big)
    newest = _seen(g, ts=3.0, blob=big)   # newest exempt
    kept = {m["id"] for m in g.list_entries()}
    # detected_old must survive over the no-detection e1/e2; newest exempt.
    assert detected_old in kept
    assert newest in kept
    assert not (e1 in kept and e2 in kept)   # at least one no-detection evicted


def test_disk_pass_evicts_detected_only_when_still_over(tmp_path):
    """When ALL evictable frames are detected and we're still over the byte cap,
    detected frames are evicted oldest-first (no-detection ones already gone)."""
    big = _jpg(1000)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=2500)
    # Big detected frames so bytes (not count) drive eviction.
    d1 = g.save(big, ts=1.0)
    g.annotate(d1, [{"label": "person"}])
    d2 = g.save(big, ts=2.0)
    g.annotate(d2, [{"label": "person"}])
    d3 = g.save(big, ts=3.0)            # newest exempt
    g.annotate(d3, [{"label": "person"}])
    g._prune()
    kept = {m["id"] for m in g.list_entries()}
    assert d3 in kept                    # newest exempt always
    assert d1 not in kept                # oldest detected evicted under pressure


def test_disk_pass_pinned_and_unanalyzed_survive_with_warning(tmp_path, caplog):
    """When only pinned / not-yet-analyzed frames remain but we're STILL over
    budget, they are NOT deleted and a warning is logged."""
    import logging
    big = _jpg(1000)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=500)  # tiny cap
    pinned = _seen(g, ts=0.0, blob=big)
    g.pin(pinned)
    fresh = g.save(big, ts=1.0)          # not analyzed
    newest = g.save(big, ts=2.0)         # newest exempt
    with caplog.at_level(logging.WARNING, logger="guard_gallery"):
        g._prune()
    kept = {m["id"] for m in g.list_entries()}
    # None of the protected frames were deleted despite being over budget.
    assert pinned in kept and fresh in kept and newest in kept
    assert any("only pinned / not-yet-analyzed" in r.message
               or "not deleting" in r.message for r in caplog.records)


# ---------------------------------------------------------------------------
# F) COUNT cap detection-aware
# ---------------------------------------------------------------------------

def test_count_cap_drops_no_detection_before_detected(tmp_path):
    g = _gallery(tmp_path, max_items=2, max_bytes=10**9)
    detected = _detected(g, ts=0.0)      # oldest but detected
    empty = _seen(g, ts=1.0)             # no-detection
    newest = g.save(_jpg(), ts=2.0)      # newest exempt
    kept = {m["id"] for m in g.list_entries()}
    assert g.count() == 2
    assert detected in kept              # detected kept over no-detection
    assert newest in kept
    assert empty not in kept


def test_count_cap_disputed_is_no_detection(tmp_path):
    """A disputed frame is dropped before a verified one under the count cap."""
    g = _gallery(tmp_path, max_items=2, max_bytes=10**9)
    disputed = g.save(_jpg(), ts=0.0)
    g.annotate_consensus(disputed, yolo_detections=[{"label": "person"}],
                         llm_labels=["dog"])
    verified = g.save(_jpg(), ts=1.0)
    g.annotate_consensus(verified, yolo_detections=[{"label": "person"}],
                         llm_labels=["person"])
    newest = g.save(_jpg(), ts=2.0)      # newest exempt, not-yet-analyzed
    kept = {m["id"] for m in g.list_entries(show_unconfirmed=True)}
    assert g.count() == 2
    assert verified in kept
    assert newest in kept
    assert disputed not in kept


# ---------------------------------------------------------------------------
# G) sweep_retention orchestration + M99 read path still works
# ---------------------------------------------------------------------------

def test_sweep_retention_runs_age_then_disk(tmp_path):
    clock = _Clock(0.0)
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9,
                 max_age_days=7, clock=clock)
    old_empty = _seen(g, ts=0.0)         # day 0, no detection -> age-pass target
    detected = _detected(g, ts=1.0)      # day 0, detected -> keep
    clock.t = 28 * 86400.0
    recent_empty = _seen(g, ts=clock.t)  # day 28 -> within window -> keep
    newest = g.save(_jpg(), ts=clock.t + 1)  # newest exempt, not analyzed
    clock.t = 30 * 86400.0               # cutoff day 23
    removed = g.sweep_retention()
    kept = {m["id"] for m in g.list_entries()}
    assert old_empty not in kept         # age pass dropped the old empty frame
    assert detected in kept              # detected always kept
    assert recent_empty in kept          # recent empty within window kept
    assert newest in kept                # newest / not-analyzed exempt
    assert removed == 1


def test_m99_consensus_read_path_intact(tmp_path):
    """M99 — annotate_consensus + the show_unconfirmed list filter still behave
    exactly as before: verified shows, disputed hidden unless flagged, and the
    detector labels live under _yolo. (Builds ON M99, doesn't change it.)"""
    g = _gallery(tmp_path, max_items=10**6, max_bytes=10**9)
    e_ok = g.save(_jpg(), ts=0.0)
    g.annotate_consensus(e_ok, yolo_detections=[{"label": "person"}],
                         llm_labels=["person"], llm_description="a person")
    e_bad = g.save(_jpg(), ts=1.0)
    g.annotate_consensus(e_bad, yolo_detections=[{"label": "person"}],
                         llm_labels=["dog"])
    ok_meta = json.loads((g.root / f"{e_ok}.json").read_text())
    assert ok_meta["consensus"] == "verified"
    assert ok_meta["_yolo"] == ["person"]
    assert ok_meta["llm_description"] == "a person"
    # disputed hidden by default, shown with the flag
    ids = {m["id"] for m in g.list_entries()}
    assert e_ok in ids and e_bad not in ids
    ids2 = {m["id"] for m in g.list_entries(show_unconfirmed=True)}
    assert e_bad in ids2
    # pure consensus helper unchanged
    assert compute_consensus(["person"], ["person"]) == "verified"
    assert compute_consensus(["person"], None) == "preliminary"
    assert compute_consensus(["person"], ["dog"]) == "disputed"


def test_pinned_disputed_frame_survives_age_and_disk(tmp_path):
    """Belt-and-braces: a PINNED frame the LLM disputed (no-detection) still
    survives both the age pass and the disk pass — pin trumps everything."""
    clock = _Clock(0.0)
    big = _jpg(1000)
    g = _gallery(tmp_path, max_items=1, max_bytes=500,
                 max_age_days=1, clock=clock)
    pinned_disputed = g.save(big, ts=0.0)
    g.annotate_consensus(pinned_disputed, yolo_detections=[{"label": "person"}],
                         llm_labels=["dog"])     # disputed -> no detection
    g.pin(pinned_disputed)
    _seen(g, ts=1.0, blob=big)                   # plain no-detection
    clock.t = 100 * 86400.0
    g.sweep_retention()
    kept = {m["id"] for m in g.list_entries(show_unconfirmed=True)}
    assert pinned_disputed in kept
