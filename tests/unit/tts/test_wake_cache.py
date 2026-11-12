"""Contract tests for M55.2 — wake-greeting WAV cache."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.tts import wake_cache as wc


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    """Redirect on-disk cache to a tmp dir + drop any stale in-memory entries.

    Without this every test would share the live ``/tmp/reachy-wake-greetings``
    dir + the process-global ``_WAKE_GREETING_CACHE`` dict, leading to flaky
    cross-test pollution. Autouse so every test in this file is hermetic.
    """
    monkeypatch.setattr(wc, "CACHE_DIR", tmp_path / "wake")
    wc._WAKE_GREETING_CACHE.clear()
    yield
    wc._WAKE_GREETING_CACHE.clear()


# ---- prebuild ------------------------------------------------------------


def test_ensure_cached_skips_already_present(tmp_path):
    voice = "en_US-lessac-low"
    calls: list[str] = []

    def synth(text: str, vid: str) -> Path:
        out = tmp_path / f"e-{len(calls)}.wav"
        out.write_bytes(f"WAV-{text}".encode())
        calls.append(text)
        return out

    wc.prebuild_wake_cache(("Yes?",), voice, synth_fn=synth)
    wc.ensure_cached(("Yes?", "Go ahead."), voice, synth_fn=synth)
    assert calls == ["Yes?", "Go ahead."]
    assert wc.get_cached_wav("Go ahead.", voice) is not None


def test_prebuild_creates_entry_per_phrase(tmp_path):
    """Three phrases in → three entries in memory + three files on disk."""
    phrases = ("Yes?", "Hmm?", "Listening.")
    voice = "en_US-lessac-low"
    synth_calls: list[str] = []

    def fake_synth(text: str, vid: str) -> Path:
        # Write a fake WAV (just unique bytes) so the prebuild stores something
        # readable. The actual format doesn't matter for cache semantics.
        out = tmp_path / f"synth-{len(synth_calls)}.wav"
        out.write_bytes(f"WAV-{text}-{vid}".encode())
        synth_calls.append(text)
        return out

    result = wc.prebuild_wake_cache(phrases, voice, synth_fn=fake_synth)
    assert len(result) == 3
    assert set(synth_calls) == set(phrases)
    # All three on-disk paths exist and live under CACHE_DIR
    for (text, v), path in result.items():
        assert v == voice
        assert path.exists()
        assert path.read_bytes() == f"WAV-{text}-{v}".encode()


def test_prebuild_tolerates_synth_failure_for_one_phrase():
    """A single synth returning None doesn't abort the rest."""
    phrases = ("Yes?", "BAD", "Listening.")
    voice = "en_US-amy-medium"

    def synth(text: str, vid: str):
        if text == "BAD":
            return None
        out = wc.CACHE_DIR / f"raw-{text}.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"WAV")
        return out

    result = wc.prebuild_wake_cache(phrases, voice, synth_fn=synth)
    # 2 succeeded, 1 failed; the dict only contains the 2 successes.
    assert len(result) == 2
    assert ("BAD", voice) not in result


def test_prebuild_tolerates_synth_exception():
    """An exception in synth_fn is logged but doesn't kill the worker."""
    phrases = ("Yes?", "boom", "Listening.")
    voice = "en_US-amy-medium"

    def synth(text: str, vid: str):
        if text == "boom":
            raise RuntimeError("simulated piper crash")
        out = wc.CACHE_DIR / f"raw-{text}.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"WAV")
        return out

    result = wc.prebuild_wake_cache(phrases, voice, synth_fn=synth)
    assert len(result) == 2  # the two good ones still landed
    assert ("Yes?", voice) in result
    assert ("Listening.", voice) in result


# ---- lookup --------------------------------------------------------------


def test_lookup_by_text_and_voice_returns_bytes():
    """Round-trip: prebuild populates, get_cached_wav returns the same bytes."""
    voice = "en_US-lessac-low"

    def synth(text: str, vid: str):
        out = wc.CACHE_DIR / "x.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"FAKEWAV-" + text.encode())
        return out

    wc.prebuild_wake_cache(("Yes?",), voice, synth_fn=synth)
    got = wc.get_cached_wav("Yes?", voice)
    assert got == b"FAKEWAV-Yes?"


def test_lookup_unknown_text_returns_none():
    """Unprimed phrase + voice combo → None (no synth fallback in this layer)."""
    assert wc.get_cached_wav("never seen", "en_US-lessac-low") is None


def test_lookup_persona_voice_mismatch_returns_none():
    """Same text, different voice = different waveform = cache miss."""
    voice_a = "en_US-lessac-low"
    voice_b = "en_GB-alan-low"

    def synth(text: str, vid: str):
        out = wc.CACHE_DIR / f"{vid}.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"WAV-" + vid.encode())
        return out

    wc.prebuild_wake_cache(("Yes?",), voice_a, synth_fn=synth)
    assert wc.get_cached_wav("Yes?", voice_a) is not None
    assert wc.get_cached_wav("Yes?", voice_b) is None


def test_lookup_falls_back_to_disk_when_memory_empty():
    """Memory dict cleared but the on-disk WAV survives → still hit."""
    voice = "en_US-lessac-low"

    def synth(text: str, vid: str):
        out = wc.CACHE_DIR / "raw.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"DISKWAV")
        return out

    wc.prebuild_wake_cache(("Yes?",), voice, synth_fn=synth)
    # Wipe memory; disk fallback should re-hydrate it.
    wc._WAKE_GREETING_CACHE.clear()
    got = wc.get_cached_wav("Yes?", voice)
    assert got == b"DISKWAV"
    # And memory should now be populated for the next call.
    assert ("Yes?", voice) in wc._WAKE_GREETING_CACHE


# ---- cache eviction ------------------------------------------------------


def test_clear_cache_drops_memory_and_disk():
    """After a persona switch, both the dict and the WAV files should go."""
    voice = "en_US-lessac-low"

    def synth(text: str, vid: str):
        out = wc.CACHE_DIR / "x.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"WAV")
        return out

    wc.prebuild_wake_cache(("Yes?", "Hmm?"), voice, synth_fn=synth)
    assert wc.cached_keys()
    assert any(wc.CACHE_DIR.iterdir())
    wc.clear_cache()
    assert wc.cached_keys() == []
    # Either the dir is empty or it was removed entirely; both are valid.
    if wc.CACHE_DIR.exists():
        assert not any(wc.CACHE_DIR.iterdir())


def test_cache_path_is_deterministic_for_same_input():
    """Hash-stable so a restart still finds the file written by the prior run."""
    p1 = wc.cache_path("Yes?", "en_US-lessac-low")
    p2 = wc.cache_path("Yes?", "en_US-lessac-low")
    assert p1 == p2
    p3 = wc.cache_path("Yes?", "en_GB-alan-low")
    assert p3 != p1  # different voice → different file


def test_cached_keys_snapshot():
    """cached_keys returns a list (not a live view) so callers can iterate."""
    voice = "en_US-amy-low"
    def synth(text: str, vid: str):
        out = wc.CACHE_DIR / "x.wav"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(b"WAV")
        return out
    wc.prebuild_wake_cache(("a", "b"), voice, synth_fn=synth)
    keys = wc.cached_keys()
    assert isinstance(keys, list)
    assert set(keys) == {("a", voice), ("b", voice)}
