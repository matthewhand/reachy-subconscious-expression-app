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

from reachy_subconscious_expression_app.wakewords import ambient_noise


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
        (0.0,    "silent"),
        (0.005,  "silent"),
        (0.01,   "quiet"),    # boundary: == silent threshold → next band
        (0.049,  "quiet"),
        (0.05,   "normal"),
        (0.14,   "normal"),
        (0.15,   "loud"),
        (0.29,   "loud"),
        (0.30,   "very_loud"),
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
    assert data["classification"] == "loud"


# ---- lifecycle ------------------------------------------------------------

def test_publisher_stop_when_never_started_is_noop(tmp_path):
    pub = _fresh_publisher(tmp_path)
    pub.stop()  # should not raise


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


# ---- M50.5 — rolling history JSONL ---------------------------------------

def _read_history_lines(path: Path) -> list[dict]:
    """Convenience: parse the JSONL file into a list of dicts."""
    if not path.exists():
        return []
    out: list[dict] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        out.append(json.loads(line))
    return out


def test_history_file_path_env_override(monkeypatch, tmp_path):
    """REACHY_AMBIENT_NOISE_HISTORY_FILE redirects the JSONL output."""
    custom = tmp_path / "custom-history.jsonl"
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_HISTORY_FILE", str(custom))
    assert ambient_noise.ambient_noise_history_file() == custom


def test_publish_once_appends_one_history_line(tmp_path, monkeypatch):
    """Each publish_once() must append exactly one line with the
    {ts, rms, classification, suppressed} contract."""
    monkeypatch.delenv("REACHY_AMBIENT_NOISE_THRESHOLDS", raising=False)
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.jsonl"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    pub.update_rms(0.07)
    pub.publish_once()
    pub.update_rms(0.18)
    pub.publish_once()
    rows = _read_history_lines(hist_p)
    assert len(rows) == 2
    for r in rows:
        assert set(r.keys()) == {"ts", "rms", "classification", "suppressed"}
        assert isinstance(r["ts"], (int, float))
        assert r["suppressed"] is False
    assert rows[0]["rms"] == pytest.approx(0.07)
    assert rows[0]["classification"] == "normal"
    assert rows[1]["rms"] == pytest.approx(0.18)
    assert rows[1]["classification"] == "loud"


def test_history_append_does_not_break_snapshot_on_failure(
        tmp_path, monkeypatch):
    """A broken history-append must NOT bubble up — the live snapshot
    contract takes precedence. publish_once() still returns True."""
    snap_p = tmp_path / "ambient.json"
    # Point history at a path whose parent dir is a regular FILE so
    # _history_append_line's mkdir + open both blow up.
    blocker = tmp_path / "history-blocker"
    blocker.write_text("not a directory")
    bad_history = blocker / "history.jsonl"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=bad_history,
    )
    pub.update_rms(0.04)
    assert pub.publish_once() is True   # snapshot still wrote
    assert snap_p.exists()


def test_history_append_records_suppression(tmp_path, monkeypatch):
    """A suppressed publish (conv app owns the mic) writes
    {rms: null, suppressed: true} — the UI uses these rows to render
    gaps in the line."""
    _set_conv_alive_age(monkeypatch, tmp_path, age_seconds=5.0)
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.jsonl"
    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    pub.update_rms(0.5)
    pub.publish_once()
    rows = _read_history_lines(hist_p)
    assert len(rows) == 1
    assert rows[0]["rms"] is None
    assert rows[0]["suppressed"] is True
    assert rows[0]["classification"] == "silent"


def test_history_prune_trips_at_threshold(tmp_path, monkeypatch):
    """When the file passes HISTORY_PRUNE_TRIGGER lines, the next publish
    trims it back to HISTORY_KEEP_AFTER_PRUNE — amortised O(1) appends."""
    snap_p = tmp_path / "ambient.json"
    hist_p = tmp_path / "history.jsonl"
    # Pre-seed with HISTORY_PRUNE_TRIGGER + 1 lines so the next publish
    # crosses the threshold. We don't go via publish_once for the seed —
    # we just synthesize lines so the test stays fast.
    with hist_p.open("w") as f:
        for i in range(ambient_noise.HISTORY_PRUNE_TRIGGER + 1):
            f.write(json.dumps({
                "ts": float(i),
                "rms": 0.05,
                "classification": "quiet",
                "suppressed": False,
            }) + "\n")
    assert ambient_noise._history_line_count(hist_p) == \
        ambient_noise.HISTORY_PRUNE_TRIGGER + 1

    pub = ambient_noise.AmbientNoisePublisher(
        path=snap_p, sample_interval=99.0, history_path=hist_p,
    )
    pub.update_rms(0.07)
    pub.publish_once()  # adds one MORE line, then prunes

    n_after = ambient_noise._history_line_count(hist_p)
    assert n_after == ambient_noise.HISTORY_KEEP_AFTER_PRUNE, \
        f"expected {ambient_noise.HISTORY_KEEP_AFTER_PRUNE} after prune, got {n_after}"
    # The newest line (just appended) must survive the prune.
    rows = _read_history_lines(hist_p)
    assert rows[-1]["rms"] == pytest.approx(0.07)


def test_history_prune_leaves_no_tmp_leftovers(tmp_path):
    """The prune uses tmp+rename atomic write — verify no .tmp files
    survive a successful prune."""
    hist_p = tmp_path / "history.jsonl"
    with hist_p.open("w") as f:
        for i in range(ambient_noise.HISTORY_PRUNE_TRIGGER + 50):
            f.write(json.dumps({
                "ts": float(i), "rms": 0.05,
                "classification": "quiet", "suppressed": False,
            }) + "\n")
    kept = ambient_noise._history_prune(
        hist_p, ambient_noise.HISTORY_KEEP_AFTER_PRUNE,
    )
    assert kept == ambient_noise.HISTORY_KEEP_AFTER_PRUNE
    leftover = [
        f.name for f in tmp_path.iterdir()
        if f.name.startswith(".ambient-noise-history.")
    ]
    assert leftover == [], f"tmp file leaked: {leftover}"


def test_history_line_count_missing_file_is_zero(tmp_path):
    assert ambient_noise._history_line_count(tmp_path / "nope.jsonl") == 0


def test_history_append_creates_parent_dir(tmp_path):
    """The append helper auto-creates the parent dir so the publisher
    doesn't have to special-case first-boot."""
    nested = tmp_path / "deep" / "nested" / "history.jsonl"
    ambient_noise._history_append_line(nested, '{"x":1}')
    assert nested.exists()
    assert nested.read_text() == '{"x":1}\n'
