"""Contract tests for the per-voice TTS latency tracker."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.tts.latency import (
    DEFAULT_S,
    MIN_SAMPLES_FOR_EMA,
    TTSLatencyTracker,
)


@pytest.fixture
def tracker(tmp_path):
    return TTSLatencyTracker(path=tmp_path / "latency.json")


def test_estimate_unknown_returns_default(tracker):
    assert tracker.estimate("nope") == DEFAULT_S


def test_estimate_uses_default_until_min_samples(tracker):
    tracker.record("piper:en_US-amy-low", 2.0)
    # Only 1 sample so far — under MIN_SAMPLES_FOR_EMA → default
    assert tracker.estimate("piper:en_US-amy-low") == DEFAULT_S


def test_estimate_uses_ema_after_min_samples(tracker):
    for _ in range(MIN_SAMPLES_FOR_EMA):
        tracker.record("piper:test", 2.0)
    est = tracker.estimate("piper:test")
    assert 1.0 < est < 3.0  # EMA centered around the input


def test_ema_reacts_to_recent_samples(tracker):
    for _ in range(5):
        tracker.record("piper:test", 3.0)
    high = tracker.estimate("piper:test")
    for _ in range(5):
        tracker.record("piper:test", 0.5)
    low = tracker.estimate("piper:test")
    assert low < high


def test_persistence_across_instances(tmp_path):
    p = tmp_path / "latency.json"
    a = TTSLatencyTracker(path=p)
    for _ in range(3):
        a.record("piper:x", 1.0)
    # New instance, same file → should see the data
    b = TTSLatencyTracker(path=p)
    assert b.estimate("piper:x") != DEFAULT_S


def test_snapshot_returns_per_voice_stats(tracker):
    tracker.record("piper:a", 1.0)
    tracker.record("piper:a", 1.2)
    tracker.record("piper:b", 0.4)
    snap = tracker.snapshot()
    assert "piper:a" in snap
    assert "piper:b" in snap
    assert snap["piper:a"]["samples"] == 2
    assert snap["piper:b"]["samples"] == 1


def test_max_tracked_separately(tracker):
    tracker.record("piper:a", 0.5)
    tracker.record("piper:a", 4.0)
    tracker.record("piper:a", 1.0)
    snap = tracker.snapshot()
    assert snap["piper:a"]["max"] == 4.0


def test_record_clamps_sub_100ms_latency_to_avoid_ema_collapse(tracker):
    """Cache-hit synths return in <10ms; clamping floors them to 0.1s so
    the EMA doesn't collapse toward zero and break headstart timing."""
    # Many cache-hit-style records
    for _ in range(20):
        tracker.record("piper:cached", 0.001)
    snap = tracker.snapshot()
    # The recorded last value should be the floor, not the raw input
    assert snap["piper:cached"]["last"] == 0.1
    # EMA also floored (within float precision)
    assert snap["piper:cached"]["ema"] >= 0.0999


def test_record_clamps_zero_too(tracker):
    tracker.record("piper:weird", 0.0)
    snap = tracker.snapshot()
    assert snap["piper:weird"]["last"] == 0.1


def test_record_does_not_clamp_above_floor(tracker):
    """Normal latencies pass through untouched."""
    tracker.record("piper:normal", 1.7)
    snap = tracker.snapshot()
    assert snap["piper:normal"]["last"] == 1.7
