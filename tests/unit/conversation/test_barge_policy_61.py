"""Issue #61 — pure barge-in / STT gating policy."""
from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.conversation import barge_policy as bp


def st(level: float, dur: float = 1.0, *, tts: bool = False, capped: bool = False) -> bp.UtteranceStats:
    frames = max(1, int(dur / 0.02))
    return bp.UtteranceStats(duration_s=dur, speech_frames=frames,
                             sq_sum=frames * (level * 32768.0) ** 2,
                             tts_overlap=tts, capped=capped)


@pytest.fixture
def pol():
    return bp.BargePolicy(bp.BargeConfig())   # fallback ambient 0.02


def test_level_is_normalised_speech_rms():
    assert st(0.05).level == pytest.approx(0.05, rel=1e-6)


def test_thresholds_follow_ambient_margins(pol):
    stt, barge, strict = pol.thresholds(0.02)
    assert stt == pytest.approx(0.02)
    assert barge == pytest.approx(0.02 * bp.db_gain(8))
    assert strict == pytest.approx(0.02 * bp.db_gain(14))


def test_idle_quiet_utterance_skips_stt(pol):
    d = pol.decide(st(0.005), busy=False, ambient=None, now=10, last_barge_ts=0)
    assert (d.action, d.reason, d.ambient_source) == (bp.SKIP, "quiet", "fallback")


def test_idle_normal_utterance_starts_turn(pol):
    assert pol.decide(st(0.03), busy=False, ambient=None, now=10, last_barge_ts=0).action == bp.TURN


def test_capped_background_skipped_but_loud_capped_kept(pol):
    assert pol.decide(st(0.03, 30, capped=True), busy=False, ambient=None, now=1,
                      last_barge_ts=0).reason == "capped-background"
    assert pol.decide(st(0.2, 30, capped=True), busy=False, ambient=None, now=1,
                      last_barge_ts=0).action == bp.TURN


def test_short_utterance_during_turn_never_interrupts(pol):
    d = pol.decide(st(0.5, 0.4), busy=True, ambient=None, now=10, last_barge_ts=0)
    assert (d.action, d.reason) == (bp.SKIP, "short-during-turn")


def test_quiet_utterance_during_turn_never_interrupts(pol):
    d = pol.decide(st(0.03, 1.5), busy=True, ambient=None, now=10, last_barge_ts=0)
    assert (d.action, d.reason) == (bp.SKIP, "quiet-during-turn")


def test_loud_long_utterance_is_a_candidate(pol):
    assert pol.decide(st(0.06, 1.5), busy=True, ambient=None, now=10,
                      last_barge_ts=0).action == bp.CANDIDATE


def test_tts_playing_needs_the_stricter_threshold(pol):
    assert pol.decide(st(0.06, 1.5), busy=True, ambient=None, now=10,
                      last_barge_ts=0).action == bp.CANDIDATE
    d = pol.decide(st(0.06, 1.5, tts=True), busy=True, ambient=None, now=10, last_barge_ts=0)
    assert (d.action, d.reason) == (bp.SKIP, "quiet-while-speaking")
    assert pol.decide(st(0.12, 1.5, tts=True), busy=True, ambient=None, now=10,
                      last_barge_ts=0).action == bp.CANDIDATE


def test_debounce_window(pol):
    assert pol.decide(st(0.1, 1.5), busy=True, ambient=None, now=11.0,
                      last_barge_ts=10.0).reason == "debounce"
    assert pol.decide(st(0.1, 1.5), busy=True, ambient=None, now=12.1,
                      last_barge_ts=10.0).action == bp.CANDIDATE
    assert pol.accept_transcript("stop that please", now=11.0, last_barge_ts=10.0) == (False, "debounce")


def test_transcript_needs_min_words(pol):
    assert pol.accept_transcript("uh", now=50, last_barge_ts=0)[0] is False
    assert pol.accept_transcript("", now=50, last_barge_ts=0)[0] is False
    assert pol.accept_transcript("wait Reachy please", now=50, last_barge_ts=0)[0] is True


def test_ambient_file_raises_the_bar(tmp_path, pol):
    f = tmp_path / "amb.json"
    f.write_text(json.dumps({"ts": time.time(), "rms_now": None, "rms_5min_avg": 0.06}))
    amb = bp.read_ambient(f, 600)
    assert amb == pytest.approx(0.06)
    d = pol.decide(st(0.08, 1.5), busy=True, ambient=amb, now=10, last_barge_ts=0)
    assert (d.action, d.ambient_source) == (bp.SKIP, "file")


def test_ambient_missing_or_stale_falls_back(tmp_path):
    assert bp.read_ambient(tmp_path / "nope.json", 600) is None
    f = tmp_path / "amb.json"
    f.write_text(json.dumps({"ts": time.time() - 3600, "rms_5min_avg": 0.06}))
    assert bp.read_ambient(f, 600) is None
    f.write_text("{not json")
    assert bp.read_ambient(f, 600) is None


def test_env_knobs(monkeypatch):
    monkeypatch.setenv("REACHY_BARGE_MIN_MS", "900")
    monkeypatch.setenv("REACHY_BARGE_MIN_WORDS", "3")
    monkeypatch.setenv("REACHY_BARGE_DEBOUNCE_S", "5")
    monkeypatch.setenv("REACHY_BARGE_ENABLED", "0")
    monkeypatch.setenv("REACHY_BARGE_MARGIN_DB", "bogus")
    c = bp.BargeConfig.from_env()
    assert (c.min_ms, c.min_words, c.debounce_s, c.enabled, c.margin_db) == (900, 3, 5, False, 8.0)


def test_merged_stats_combine():
    a, b = st(0.05, 1.0), st(0.05, 0.5, tts=True)
    m = a.merged(b)
    assert m.duration_s == pytest.approx(1.5) and m.tts_overlap and m.level == pytest.approx(0.05)
