"""Guard-alert phrase bank + fingerprint / ensure-cached."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.tts import guard_cache as gc
from reachy_subconscious_expression_app.tts import wake_cache as wc


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(wc, "CACHE_DIR", tmp_path / "wake")
    wc._WAKE_GREETING_CACHE.clear()
    yield
    wc._WAKE_GREETING_CACHE.clear()


def test_cached_alert_phrases_are_indoor_only():
    phrases = gc.cached_alert_phrases()
    blob = " ".join(phrases).lower()
    assert any("weapon" in p.lower() for p in phrases)
    assert any("two people" in p.lower() for p in phrases)
    assert any("entering guard" in p.lower() for p in phrases)
    assert "dog" not in blob
    assert "cat" not in blob


def test_fingerprint_changes_when_phrase_or_voice_changes():
    a = ("hello", "there")
    assert gc.fingerprint(a, "v1") == gc.fingerprint(("there", "hello"), "v1")
    assert gc.fingerprint(a, "v1") != gc.fingerprint(a, "v2")
    assert gc.fingerprint(a, "v1") != gc.fingerprint(("hello",), "v1")


def _synth(tmp_path):
    n = {"i": 0}

    def synth(text: str, vid: str) -> Path:
        n["i"] += 1
        p = tmp_path / f"s{n['i']}.wav"
        p.write_bytes(f"WAV-{text}-{vid}".encode())
        return p

    synth.calls = n
    return synth


def test_ensure_cached_skips_hits_and_synths_missing(tmp_path):
    voice = "en_US-lessac-low"
    synth = _synth(tmp_path)
    first = gc.ensure_cached(("A", "B"), voice, synth_fn=synth)
    assert len(first) == 2
    assert synth.calls["i"] == 2
    second = gc.ensure_cached(("A", "B", "C"), voice, synth_fn=synth)
    assert set(k[0] for k in second) == {"C"}
    assert synth.calls["i"] == 3
    assert wc.get_cached_wav("A", voice) is not None
    # Fingerprint is the FULL indoor bank, not this toy set.
    assert gc.fingerprint(("A", "B", "C"), voice) == gc.fingerprint(
        ("C", "A", "B"), voice)


def test_phrases_changed_true_until_ensure_stamps(tmp_path):
    voice = "en_US-amy-medium"
    assert gc.phrases_changed(voice) is True
    gc.ensure_cached(gc.cached_alert_phrases(), voice, synth_fn=_synth(tmp_path))
    assert gc.phrases_changed(voice) is False
