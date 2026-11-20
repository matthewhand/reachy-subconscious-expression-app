"""Issue #259 — Reachy's own voice is not "noise".

A spoken announcement while asleep must not trip noise-to-Statue, and it
must not flip the noise antenna either (noise wake is still listening).
A cross-process marker file carries "Reachy is speaking until <epoch>".
"""
from __future__ import annotations

import json
import time

import pytest

from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.core import user_settings
from reachy_subconscious_expression_app.guardian import noise_wake
from reachy_subconscious_expression_app.guardian.noise_wake import (
    NoiseWakeConfig, NoiseWakePolicy)
from tests.unit.guardian.test_noise_to_statue_63 import _Clock, _guardian
from tests.unit.guardian.test_sleep_lock import env  # noqa: F401 — fixture


@pytest.fixture(autouse=True)
def _marker(env, monkeypatch, tmp_path):
    night_volume.STATE_FILE.write_text(json.dumps({"enabled": False}))
    monkeypatch.setenv("REACHY_OWN_SPEECH_FILE", str(tmp_path / "own-speech"))
    noise_wake._own_speech_cache_reset()
    return env


def test_marker_round_trip_and_expiry():
    now = time.time()
    assert noise_wake.own_speech_active(now=now) is False
    assert noise_wake.note_own_speech_until(now + 5.0) is True
    noise_wake._own_speech_cache_reset()
    assert noise_wake.own_speech_active(now=now) is True
    noise_wake._own_speech_cache_reset()
    assert noise_wake.own_speech_active(now=now + 6.0) is False


def test_marker_is_capped_so_a_stale_file_cannot_deafen_forever():
    now = time.time()
    noise_wake.note_own_speech_until(now + 10_000)
    noise_wake._own_speech_cache_reset()
    assert noise_wake.own_speech_active(now=now) is False


def test_garbage_marker_is_ignored(tmp_path):
    noise_wake.own_speech_file().write_text("banana")
    noise_wake._own_speech_cache_reset()
    assert noise_wake.own_speech_active() is False


def test_own_speech_blocks_noise_wake_but_keeps_it_listening(
        env, monkeypatch):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    assert g.sleep(reason="voice")
    user_settings.set_value("noise_wake_enabled", True)
    clk = _Clock()
    g._noise_policy = NoiseWakePolicy(
        NoiseWakeConfig(min_s=0.2, cooldown_s=5, grace_s=0.0, gap_s=0.1),
        ambient_fn=lambda: 0.003, clock=clk)
    monkeypatch.setattr(g, "_noise_wake_worker",
                        lambda reason: spawns.append("NOISE"))
    noise_wake.note_own_speech_until(time.time() + 30.0)
    noise_wake._own_speech_cache_reset()
    for _ in range(30):                        # loud, sustained: our own voice
        clk.t += 0.03
        g._on_noise_sample(0.1)
    time.sleep(0.1)
    assert "NOISE" not in spawns
    # Still listening for noise: the right antenna must not drop.
    assert g._noise_wake_listening() is True
    # Speech over: real noise wakes it again.
    noise_wake.note_own_speech_until(time.time() - 1.0)
    noise_wake._own_speech_cache_reset()
    for _ in range(30):
        clk.t += 0.03
        g._on_noise_sample(0.1)
    time.sleep(0.2)
    assert spawns.count("NOISE") == 1
