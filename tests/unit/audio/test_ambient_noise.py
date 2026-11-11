"""Contract tests for M50.1 — ambient-noise rolling-RMS publisher.

Covers:

- compute_rms() correctness on known inputs (silence, sine wave, int16
  scaling).
- classify() boundary behavior across all 5 bands.
- Rolling 5-min + 30-min average matches a manual mean.
- Atomic file write leaves no temp-file droppings on success.
- Suppression when /tmp/reachy-conv-alive is fresh; resumption when
  stale.
- Threshold + sample-interval env overrides.
- The publisher start/stop lifecycle is a no-op when never started.

We avoid any real sounddevice / mic dependency — the module is pure
(takes numpy arrays / lists) and is unit-testable on a CI box.
"""

from __future__ import annotations

import json
import math
import os
import time
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.audio import ambient_noise


@pytest.fixture(autouse=True)
def _isolate_thresholds_file(tmp_path, monkeypatch):
    """Point the persistent thresholds file at a per-test tmp path so the
    env/default precedence tests aren't shadowed by a real UI-edited file, and
    the file-precedence tests have a hermetic place to write."""
    monkeypatch.setenv(
        "REACHY_AMBIENT_NOISE_THRESHOLDS_FILE",
        str(tmp_path / "ambient-thresholds.json"),
    )


@pytest.fixture(autouse=True)
def _isolate_conv_alive_file(tmp_path, monkeypatch):
    """Point CONV_ALIVE_FILE at a per-test tmp path (absent by default) so no
    test reads the LIVE robot's /tmp/reachy-conv-alive heartbeat. When the
    deployed guardian is running that file is fresh, which suppresses
    publishing and regressed test_publish_once_appends_one_history_entry after
    the 2026-06-16 deploy. The suppression tests override this explicitly via
    _set_conv_alive_age()."""
    monkeypatch.setattr(
        ambient_noise, "CONV_ALIVE_FILE", tmp_path / "conv-alive-absent",
    )


# ---- compute_rms ----------------------------------------------------------

def test_compute_rms_silence_is_zero():
    assert ambient_noise.compute_rms([0, 0, 0, 0, 0]) == 0.0


def test_compute_rms_empty_input_is_zero():
    assert ambient_noise.compute_rms([]) == 0.0


def test_compute_rms_int16_full_scale():
    """All-max-positive int16 should normalise to ~1.0."""
    samples = [32767] * 128
    rms = ambient_noise.compute_rms(samples)
    assert rms == pytest.approx(1.0, abs=1e-3)


def test_compute_rms_sine_wave_amplitude_half():
    """A sine wave of amplitude 0.5 has RMS = 0.5/sqrt(2) ≈ 0.3536."""
    n = 1024
    samples = [0.5 * math.sin(2 * math.pi * i / 64) for i in range(n)]
    rms = ambient_noise.compute_rms(samples)
    assert rms == pytest.approx(0.5 / math.sqrt(2), abs=1e-3)


def test_compute_rms_int16_sine_scales_correctly():
    """Same shape but at int16 scale: should match the float case."""
    n = 1024
    amp = int(0.5 * 32768)
    samples = [int(amp * math.sin(2 * math.pi * i / 64)) for i in range(n)]
    rms = ambient_noise.compute_rms(samples)
    assert rms == pytest.approx(0.5 / math.sqrt(2), abs=1e-2)


# ---- classify -------------------------------------------------------------

@pytest.mark.parametrize(
    "rms,expected",
    [
        # Default bands lowered 2026-06-06 (silent 0.005 / quiet 0.025 /
        # normal 0.08 / loud 0.16) — see DEFAULT_THRESHOLDS.
        (0.0,    "silent"),
        (0.004,  "silent"),
        (0.005,  "quiet"),    # boundary: == silent threshold → next band
        (0.024,  "quiet"),
        (0.025,  "normal"),   # boundary
        (0.07,   "normal"),
        (0.08,   "loud"),     # boundary
        (0.15,   "loud"),
        (0.16,   "very_loud"),  # boundary
        (0.99,   "very_loud"),
        (None,   "silent"),   # missing data → conservative
    ],
)
def test_classify_boundaries(rms, expected):
    assert ambient_noise.classify(rms) == expected


def test_classify_respects_custom_thresholds():
    th = {"silent": 0.001, "quiet": 0.01, "normal": 0.05, "loud": 0.1}
    assert ambient_noise.classify(0.0005, th) == "silent"
    assert ambient_noise.classify(0.005, th) == "quiet"
    assert ambient_noise.classify(0.03, th) == "normal"
    assert ambient_noise.classify(0.08, th) == "loud"
    assert ambient_noise.classify(0.2, th) == "very_loud"


# ---- thresholds() env parsing --------------------------------------------

def test_thresholds_default_when_env_absent(monkeypatch):
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


def test_thresholds_override_from_env(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_THRESHOLDS", "0.02,0.08,0.2,0.5")
    th = ambient_noise.thresholds()
    assert th == {"silent": 0.02, "quiet": 0.08, "normal": 0.2, "loud": 0.5}


def test_thresholds_malformed_env_falls_back(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_THRESHOLDS", "not,a,number,list")
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


def test_thresholds_wrong_arity_falls_back(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_THRESHOLDS", "0.1,0.2,0.3")
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


def test_thresholds_non_ascending_falls_back(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_THRESHOLDS", "0.5,0.4,0.3,0.2")
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


# ---- thresholds() persistent-file precedence + set_thresholds() ----------

def test_thresholds_file_overrides_env(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_THRESHOLDS", "0.02,0.08,0.2,0.5")
    assert ambient_noise.set_thresholds(
        {"silent": 0.03, "quiet": 0.09, "normal": 0.22, "loud": 0.44}) is True
    # The persistent (UI) file wins over the env CSV.
    assert ambient_noise.thresholds() == {
        "silent": 0.03, "quiet": 0.09, "normal": 0.22, "loud": 0.44}


def test_set_thresholds_roundtrip(monkeypatch):
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    assert ambient_noise.set_thresholds(
        {"silent": 0.01, "quiet": 0.06, "normal": 0.2, "loud": 0.4}) is True
    assert ambient_noise.thresholds()["quiet"] == 0.06


def test_set_thresholds_rejects_non_ascending():
    assert ambient_noise.set_thresholds(
        {"silent": 0.5, "quiet": 0.4, "normal": 0.3, "loud": 0.2}) is False
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


def test_set_thresholds_rejects_out_of_range():
    assert ambient_noise.set_thresholds(
        {"silent": 0.01, "quiet": 0.05, "normal": 0.15, "loud": 1.5}) is False


def test_set_thresholds_rejects_missing_key():
    assert ambient_noise.set_thresholds({"silent": 0.01, "quiet": 0.05}) is False


def test_corrupt_thresholds_file_falls_back(monkeypatch):
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    Path(os.environ["REACHY_AMBIENT_NOISE_THRESHOLDS_FILE"]).write_text("{not json")
    assert ambient_noise.thresholds() == ambient_noise.DEFAULT_THRESHOLDS


def test_publisher_live_refreshes_thresholds(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    pub = ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "amb.json", history_path=tmp_path / "hist.json")
    # Edit thresholds AFTER construction — publish_once must pick them up live.
    ambient_noise.set_thresholds(
        {"silent": 0.02, "quiet": 0.08, "normal": 0.2, "loud": 0.5})
    pub.publish_once()
    data = json.loads((tmp_path / "amb.json").read_text())
    assert data["thresholds"]["loud"] == 0.5


def test_sample_interval_env_override(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_SAMPLE_S", "2.5")
    assert ambient_noise.sample_interval_s() == 2.5


def test_sample_interval_env_invalid_falls_back(monkeypatch):
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_SAMPLE_S", "garbage")
    assert ambient_noise.sample_interval_s() == ambient_noise.DEFAULT_SAMPLE_INTERVAL_S


# ---- rolling averages -----------------------------------------------------

def _fresh_publisher(tmp_path: Path) -> ambient_noise.AmbientNoisePublisher:
    """Helper: build a publisher pointed at a tmp file, never start the
    background thread (we drive the timer manually via publish_once)."""
    return ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "ambient.json", sample_interval=99.0,
    )


def test_rolling_5min_avg_matches_mean(tmp_path):
    pub = _fresh_publisher(tmp_path)
    # Feed 60 samples, one per slot, spaced 0.5 s apart in fake-wallclock.
    base = time.time()
    values = [i * 0.001 for i in range(60)]  # 0.000 .. 0.059
    for i, v in enumerate(values):
        pub.update_rms(v, now=base + i * ambient_noise.SLOT_WIDTH_S)
    snap = pub.snapshot(now=base + 60 * ambient_noise.SLOT_WIDTH_S)
    assert snap["samples_n"] == 60
    assert snap["rms_5min_avg"] == pytest.approx(sum(values) / len(values))


def test_rolling_30min_avg_matches_manual_mean(tmp_path):
    pub = _fresh_publisher(tmp_path)
    base = time.time()
    n = 200
    values = [0.05 + 0.01 * (i % 7) for i in range(n)]
    for i, v in enumerate(values):
        pub.update_rms(v, now=base + i * ambient_noise.SLOT_WIDTH_S)
    snap = pub.snapshot(now=base + n * ambient_noise.SLOT_WIDTH_S)
    assert snap["rms_30min_avg"] == pytest.approx(sum(values) / n, abs=1e-9)


def test_rolling_window_evicts_oldest_past_5min(tmp_path):
    """Feeding > 600 slots evicts the early ones from the 5-min deque."""
    pub = _fresh_publisher(tmp_path)
    base = time.time()
    # 700 slots: deque(maxlen=600) keeps the last 600.
    for i in range(700):
        v = 1.0 if i < 100 else 0.0  # first 100 hot, then silent
        pub.update_rms(v, now=base + i * ambient_noise.SLOT_WIDTH_S)
    snap = pub.snapshot(now=base + 700 * ambient_noise.SLOT_WIDTH_S)
    # All 100 hot slots have been evicted from the 5-min window; mean
    # should be 0.
    assert snap["rms_5min_avg"] == pytest.approx(0.0, abs=1e-9)
    # The 30-min window (maxlen=3600) still holds them all.
    assert snap["rms_30min_avg"] == pytest.approx(100 / 700, abs=1e-3)


def test_update_rms_coalesces_within_slot(tmp_path):
    """Multiple updates inside one 500 ms slot only append once."""
    pub = _fresh_publisher(tmp_path)
    base = time.time()
    pub.update_rms(0.1, now=base)
    pub.update_rms(0.2, now=base + 0.05)   # same slot
    pub.update_rms(0.3, now=base + 0.4)    # still same slot (< 0.5 s)
    pub.update_rms(0.4, now=base + 0.6)    # new slot
    snap = pub.snapshot(now=base + 0.7)
    assert snap["samples_n"] == 2  # one append per slot


# ---- file write + atomicity ----------------------------------------------

def test_publish_once_writes_file_with_full_schema(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    p = tmp_path / "ambient.json"
    pub = ambient_noise.AmbientNoisePublisher(path=p, sample_interval=99.0)
    pub.update_rms(0.07)  # in the "normal" band
    assert pub.publish_once() is True
    assert p.exists()
    data = json.loads(p.read_text())
    expected_keys = {"ts", "rms_now", "rms_5min_avg", "rms_30min_avg",
                     "classification", "samples_n", "suppressed",
                     "thresholds"}
    assert expected_keys.issubset(set(data.keys()))
    assert data["thresholds"] == ambient_noise.DEFAULT_THRESHOLDS
    assert data["samples_n"] >= 1
    # Suppressed depends on conv-alive — clean it up below.


def test_atomic_write_no_partial_files_on_success(tmp_path):
    p = tmp_path / "ambient.json"
    pub = ambient_noise.AmbientNoisePublisher(path=p, sample_interval=99.0)
    pub.update_rms(0.04)
    assert pub.publish_once() is True
    leftover = [f.name for f in tmp_path.iterdir()
                if f.name.startswith(".ambient-noise.")]
    assert leftover == [], f"temp file leaked: {leftover}"
    assert (tmp_path / "ambient.json").exists()


def test_atomic_write_cleans_tmp_on_failure(tmp_path, monkeypatch):
    """If os.replace raises, the tempfile should still be removed."""
    p = tmp_path / "ambient.json"

    def boom(*a, **kw):
        raise OSError("simulated replace failure")

    monkeypatch.setattr(ambient_noise.os, "replace", boom)
    with pytest.raises(OSError):
        ambient_noise._atomic_write(p, {"x": 1})
    leftover = [f.name for f in tmp_path.iterdir()
                if f.name.startswith(".ambient-noise.")]
    assert leftover == [], f"temp file leaked on failure: {leftover}"


# ---- suppression on conv-alive -------------------------------------------

def _set_conv_alive_age(monkeypatch, tmp_path, age_seconds: float | None):
    """Point CONV_ALIVE_FILE at a tmp file, set its mtime to ``now - age``.
    None → no file at all.
    """
    fake_path = tmp_path / "conv-alive"
    monkeypatch.setattr(ambient_noise, "CONV_ALIVE_FILE", fake_path)
    if age_seconds is None:
        if fake_path.exists():
            fake_path.unlink()
        return
    fake_path.write_text("alive")
    t = time.time() - age_seconds
    os.utime(fake_path, (t, t))


def test_publish_suppressed_when_conv_alive_fresh(tmp_path, monkeypatch):
    _set_conv_alive_age(monkeypatch, tmp_path, age_seconds=5.0)
    p = tmp_path / "ambient.json"
    pub = ambient_noise.AmbientNoisePublisher(path=p, sample_interval=99.0)
    pub.update_rms(0.5)  # "very_loud" if not suppressed
    pub.publish_once()
    data = json.loads(p.read_text())
    assert data["suppressed"] is True
    assert data["rms_now"] is None
    assert data["classification"] == "silent"  # None → "silent" floor


def test_publish_resumed_when_conv_alive_stale(tmp_path, monkeypatch):
    _set_conv_alive_age(monkeypatch, tmp_path, age_seconds=120.0)
    p = tmp_path / "ambient.json"
    pub = ambient_noise.AmbientNoisePublisher(path=p, sample_interval=99.0)
    pub.update_rms(0.07)
    pub.publish_once()
    data = json.loads(p.read_text())
    assert data["suppressed"] is False
    assert data["rms_now"] == pytest.approx(0.07)
    assert data["classification"] == "normal"


def test_publish_resumed_when_conv_alive_missing(tmp_path, monkeypatch):
    _set_conv_alive_age(monkeypatch, tmp_path, age_seconds=None)
    p = tmp_path / "ambient.json"
    pub = ambient_noise.AmbientNoisePublisher(path=p, sample_interval=99.0)
    pub.update_rms(0.2)
    pub.publish_once()
    data = json.loads(p.read_text())
    assert data["suppressed"] is False
    assert data["rms_now"] == pytest.approx(0.2)
    # 0.2 is past the (lowered 2026-06-06) loud edge of 0.16 -> very_loud.
    assert data["classification"] == "very_loud"


# ---- lifecycle ------------------------------------------------------------

def test_publisher_stop_when_never_started_is_noop(tmp_path):
    pub = _fresh_publisher(tmp_path)
    assert pub._thread is None  # never started
    pub.stop()  # should not raise
    assert pub._thread is None  # clean no-op — nothing spun up or left dangling


def test_file_path_env_override(monkeypatch, tmp_path):
    custom = tmp_path / "custom-ambient.json"
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_FILE", str(custom))
    assert ambient_noise.ambient_noise_file() == custom


# ---- module-level singleton -----------------------------------------------

def test_singleton_returns_same_instance():
    ambient_noise.reset_publisher_for_tests()
    try:
        a = ambient_noise.get_publisher()
        b = ambient_noise.get_publisher()
        assert a is b
    finally:
        ambient_noise.reset_publisher_for_tests()


# ---- M50.5 — in-memory history deque + tmpfs snapshot --------------------
#
# Re-shaped 2026-05-17: the original cut wrote each tick to a
# SD-card-resident append-JSONL. Per user correction ("the serverside
# should just be in memory i dont need it wearing out the disk for
# this") the publisher now keeps a bounded in-memory deque and rewrites
# the WHOLE deque to a tmpfs JSON file every tick. These tests pin the
# new shape; the original JSONL/prune tests are gone (the code they
# guarded is gone too).


def _read_history_snapshot(path: Path) -> list[dict]:
    """Convenience: parse the tmpfs snapshot (JSON array of entries)."""
    if not path.exists():
        return []
    return json.loads(path.read_text())


def test_history_file_path_env_override(monkeypatch, tmp_path):
    """REACHY_AMBIENT_NOISE_HISTORY_FILE redirects the snapshot output."""
    custom = tmp_path / "custom-history.json"
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(custom))
    assert ambient_noise.ambient_noise_history_file() == custom


def test_history_file_default_is_tmpfs(monkeypatch):
    """Default lives on /tmp (tmpfs/RAM on the Pi) so per-tick rewrites
    don't touch the SD card. Pin the default so a future refactor
    doesn't accidentally point it back at ~/.local/state/reachy/."""
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", raising=False)
    p = ambient_noise.ambient_noise_history_file()
    assert str(p).startswith("/tmp/"), f"expected /tmp/ default, got {p}"


def test_publish_once_appends_one_history_entry(tmp_path, monkeypatch):
    """Each publish_once() must append exactly one entry with the
    {ts, rms, classification, suppressed} contract to the in-memory
    deque AND mirror the whole deque to the snapshot file."""
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    pub.update_rms(0.07)
    pub.publish_once()
    pub.update_rms(0.18)
    pub.publish_once()
    rows = _read_history_snapshot(hist_p)
    assert len(rows) == 2
    for r in rows:
        assert set(r.keys()) == {"ts", "rms", "classification", "suppressed"}
        assert isinstance(r["ts"], (int, float))
        assert r["suppressed"] is False
    assert rows[0]["rms"] == pytest.approx(0.07)
    assert rows[0]["classification"] == "normal"
    assert rows[1]["rms"] == pytest.approx(0.18)
    # 0.18 is past the (lowered 2026-06-06) loud edge of 0.16 -> very_loud.
    assert rows[1]["classification"] == "very_loud"
    # The in-memory deque and the on-disk snapshot agree.
    in_memory = pub.history_snapshot()
    assert in_memory == rows


def test_history_snapshot_failure_does_not_break_publish(
        tmp_path, monkeypatch):
    """A broken snapshot write must NOT bubble up — the live snapshot
    contract takes precedence. publish_once() still returns True and
    the in-memory deque still records the entry."""
    snap_p = tmp_path / "ambient.json"
    # Point history at a path whose parent dir is a regular FILE so
    # _atomic_write_history's mkdir + open both blow up.
    blocker = tmp_path / "history-blocker"
    blocker.write_text("not a directory")
    bad_history = blocker / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=bad_history,
    )
    pub.update_rms(0.04)
    assert pub.publish_once() is True   # snapshot still wrote
    assert snap_p.exists()
    # The in-memory deque is the source of truth and is unaffected.
    assert len(pub.history_snapshot()) == 1


def test_history_records_suppression(tmp_path, monkeypatch):
    """A suppressed publish (conv app owns the mic) writes
    {rms: null, suppressed: true} — the UI uses these entries to render
    gaps in the line."""
    _set_conv_alive_age(monkeypatch, tmp_path, age_seconds=5.0)
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    pub.update_rms(0.5)
    pub.publish_once()
    rows = _read_history_snapshot(hist_p)
    assert len(rows) == 1
    assert rows[0]["rms"] is None
    assert rows[0]["suppressed"] is True
    assert rows[0]["classification"] == "silent"


def test_history_deque_is_bounded(tmp_path, monkeypatch):
    """The in-memory deque caps at HISTORY_MAXLEN — feeding more entries
    silently evicts the oldest. No SD wear; no prune trigger; no temp
    files; nothing to garbage-collect.

    The bound logic is maxlen-agnostic, so we patch HISTORY_MAXLEN small to
    exercise eviction WITHOUT 3650 O(deque) disk rewrites: _record_history
    rewrites the whole deque to disk per call (fine in prod at ~1 call /
    sample interval, but ~60-90s of SD-card I/O when a test hammers it at the
    real 3600 maxlen — that slow run was the 'ambient timing' gate flake that
    timed out under load). n stays = MAXLEN + 50 so the eviction assertions
    are identical."""
    monkeypatch.setattr(ambient_noise, "HISTORY_MAXLEN", 50)
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    base = time.time()
    n = ambient_noise.HISTORY_MAXLEN + 50
    for i in range(n):
        pub._record_history({
            "ts": base + i,
            "rms_now": 0.05,
            "classification": "quiet",
            "suppressed": False,
        })
    all_entries = pub.history_snapshot()
    assert len(all_entries) == ambient_noise.HISTORY_MAXLEN
    # The OLDEST entries fell off; only the tail survives.
    assert all_entries[0]["ts"] == pytest.approx(base + 50)
    assert all_entries[-1]["ts"] == pytest.approx(base + n - 1)
    # And the on-disk snapshot matches — same bounded copy.
    rows = _read_history_snapshot(hist_p)
    assert len(rows) == ambient_noise.HISTORY_MAXLEN


def test_history_ages_out_older_than_window(tmp_path, monkeypatch):
    """Issue #46 item 2: age by time, not a 3600-row forever rewrite."""
    monkeypatch.setattr(ambient_noise, "HISTORY_WINDOW_S", 600.0)
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "ambient.json", sample_interval=99.0,
        history_path=hist_p,
    )
    now = 1_700_000_000.0
    for ts in (now - 900, now - 300, now - 10):
        pub._record_history({
            "ts": ts, "rms_now": 0.05,
            "classification": "quiet", "suppressed": False,
        }, now=now)
    kept = pub.history_snapshot()
    assert [e["ts"] for e in kept] == [now - 300, now - 10]
    rows = _read_history_snapshot(hist_p)
    assert [e["ts"] for e in rows] == [now - 300, now - 10]


def test_history_keeps_entry_with_missing_ts(tmp_path, monkeypatch):
    """A just-recorded row with ts=None must not be pruned on the same tick."""
    monkeypatch.setattr(ambient_noise, "HISTORY_WINDOW_S", 600.0)
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "ambient.json", sample_interval=99.0,
        history_path=hist_p,
    )
    pub._record_history({
        "ts": None, "rms_now": 0.05,
        "classification": "quiet", "suppressed": False,
    }, now=1_700_000_000.0)
    kept = pub.history_snapshot()
    assert len(kept) == 1
    assert kept[0]["ts"] is None
    assert _read_history_snapshot(hist_p) == kept


def test_history_write_size_stable_after_window_fills(tmp_path, monkeypatch):
    """Once the window is full, each rewrite stays about the same size."""
    monkeypatch.setattr(ambient_noise, "HISTORY_WINDOW_S", 100.0)
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "ambient.json", sample_interval=99.0,
        history_path=hist_p,
    )
    sizes = []
    for t in range(0, 401, 10):
        pub._record_history({
            "ts": float(t), "rms_now": 0.05,
            "classification": "quiet", "suppressed": False,
        }, now=float(t))
        sizes.append(hist_p.stat().st_size)
    assert len(pub.history_snapshot()) <= 11  # 100 s window / 10 s step
    # Last two full-window writes must not grow (one-in, one-out).
    assert sizes[-1] == sizes[-2]


def test_history_snapshot_filters_by_since_s(tmp_path, monkeypatch):
    """history_snapshot(since_s=...) drops entries older than the cutoff."""
    monkeypatch.setattr(ambient_noise, "HISTORY_WINDOW_S", 24 * 3600.0)
    pub = ambient_noise.AmbientNoisePublisher(
        path=tmp_path / "ambient.json", sample_interval=99.0,
        history_path=tmp_path / "history.json",
    )
    now = time.time()
    # Seed entries directly via _record_history with explicit ts.
    for ts in (now - 7200, now - 600, now - 30):
        pub._record_history({
            "ts": ts, "rms_now": 0.05,
            "classification": "quiet", "suppressed": False,
        })
    # since_s=300 keeps only the now-30 entry.
    filtered = pub.history_snapshot(since_s=300, now=now)
    assert len(filtered) == 1
    assert filtered[0]["ts"] == pytest.approx(now - 30)
    # since_s=900 keeps the now-600 and now-30 entries.
    filtered2 = pub.history_snapshot(since_s=900, now=now)
    assert [e["ts"] for e in filtered2] == [pytest.approx(now - 600),
                                            pytest.approx(now - 30)]
    # since_s=None returns the full deque (3 entries).
    assert len(pub.history_snapshot(since_s=None)) == 3


def test_history_snapshot_leaves_no_tmp_leftovers(tmp_path):
    """The snapshot rewrite uses tmp+rename atomic write — verify no
    .tmp files survive."""
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.json"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    for _ in range(5):
        pub.update_rms(0.05)
        pub.publish_once()
    leftover = [
        f.name for f in tmp_path.iterdir()
        if f.name.startswith(".ambient-noise-history.")
    ]
    assert leftover == [], f"tmp file leaked: {leftover}"


def test_history_snapshot_creates_parent_dir(tmp_path):
    """The atomic-write helper auto-creates the parent dir so the
    publisher doesn't have to special-case first-boot."""
    nested = tmp_path / "deep" / "nested" / "history.json"
    ambient_noise._atomic_write_history(nested, [{"x": 1}])
    assert nested.exists()
    assert json.loads(nested.read_text()) == [{"x": 1}]
