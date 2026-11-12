"""Peak audio normalization — config (default OFF, persistent, validated) +
the pure numpy normalize function + the file-based WAV helper.

The persistent file is redirected to ``tmp_path`` so nothing touches the real
state dir.
"""

from __future__ import annotations

import json
import wave

import numpy as np
import pytest

from reachy_subconscious_expression_app.tts import normalize


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(normalize, "NORMALIZE_FILE", tmp_path / "tts-normalize.json")


# ---- config --------------------------------------------------------------

def test_default_is_off():
    assert normalize.enabled() is False
    assert normalize.target() == normalize.DEFAULT_TARGET
    assert normalize.config() == (False, normalize.DEFAULT_TARGET)


def test_set_config_roundtrip():
    assert normalize.set_config(enabled=True, target=0.8) is True
    assert normalize.enabled() is True
    assert normalize.target() == 0.8
    assert normalize.config() == (True, 0.8)


def test_set_config_persists_to_file():
    normalize.set_config(enabled=True, target=0.9)
    assert json.loads(normalize.NORMALIZE_FILE.read_text()) == {
        "enabled": True, "target": 0.9}


def test_set_config_rejects_out_of_range_target():
    assert normalize.set_config(enabled=True, target=0.0) is False
    assert normalize.set_config(enabled=True, target=-0.5) is False
    assert normalize.set_config(enabled=True, target=1.5) is False
    assert normalize.config() == (False, normalize.DEFAULT_TARGET)  # nothing persisted


def test_set_config_rejects_bad_types():
    assert normalize.set_config(enabled=True, target="loud") is False


def test_set_config_partial_keeps_other_key():
    assert normalize.set_config(enabled=True, target=0.8) is True
    assert normalize.set_config(target=0.6) is True          # enabled unchanged
    assert normalize.config() == (True, 0.6)
    assert normalize.set_config(enabled=False) is True       # target unchanged
    assert normalize.config() == (False, 0.6)
    assert json.loads(normalize.NORMALIZE_FILE.read_text()) == {
        "enabled": False, "target": 0.6}


def test_set_config_partial_still_validates_provided_target():
    normalize.set_config(enabled=True, target=0.8)
    assert normalize.set_config(target=1.5) is False
    assert normalize.set_config(target="loud") is False
    assert normalize.config() == (True, 0.8)                 # untouched


def test_corrupt_file_falls_back_to_default():
    normalize.NORMALIZE_FILE.write_text("{not json")
    assert normalize.config() == (False, normalize.DEFAULT_TARGET)


def test_out_of_range_target_in_file_uses_default():
    normalize.NORMALIZE_FILE.write_text(json.dumps({"enabled": True, "target": 9}))
    assert normalize.config() == (True, normalize.DEFAULT_TARGET)


# ---- peak_normalize (pure) -----------------------------------------------

def test_quiet_signal_boosted_to_target():
    quiet = (np.sin(np.linspace(0, 6.28, 500)) * 0.04).astype(np.float32)
    out = normalize.peak_normalize(quiet, 0.95)
    assert float(np.max(np.abs(out))) == pytest.approx(0.95, abs=1e-4)


def test_loud_signal_scaled_down_to_target():
    loud = (np.sin(np.linspace(0, 6.28, 500)) * 1.0).astype(np.float32)
    out = normalize.peak_normalize(loud, 0.95)
    assert float(np.max(np.abs(out))) == pytest.approx(0.95, abs=1e-4)
    assert float(np.max(np.abs(out))) <= 1.0


def test_silence_unchanged_no_div_by_zero():
    silence = np.zeros(100, dtype=np.float32)
    out = normalize.peak_normalize(silence, 0.95)
    assert np.array_equal(out, silence)


def test_empty_unchanged():
    empty = np.zeros(0, dtype=np.float32)
    out = normalize.peak_normalize(empty, 0.95)
    assert out.size == 0


def test_default_target_when_unspecified():
    quiet = (np.sin(np.linspace(0, 6.28, 200)) * 0.1).astype(np.float32)
    out = normalize.peak_normalize(quiet)
    assert float(np.max(np.abs(out))) == pytest.approx(normalize.DEFAULT_TARGET, abs=1e-4)


# ---- normalized_wav_file -------------------------------------------------

def _write_wav(path, amp_frac, *, rate=16000, n=1600, sampwidth=2):
    data = (np.sin(np.linspace(0, 6.28, n)) * amp_frac * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return path


def _peak_frac(path):
    with wave.open(str(path), "rb") as w:
        frames = w.readframes(w.getnframes())
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    return float(np.max(np.abs(data)))


def test_normalized_wav_file_boosts_quiet(tmp_path):
    src = _write_wav(tmp_path / "quiet.wav", 0.04)
    out = normalize.normalized_wav_file(src, 0.95)
    assert out != src
    assert _peak_frac(out) == pytest.approx(0.95, abs=2e-3)


def test_normalized_wav_file_is_cached(tmp_path):
    src = _write_wav(tmp_path / "quiet.wav", 0.04)
    first = normalize.normalized_wav_file(src, 0.95)
    mtime = first.stat().st_mtime_ns
    second = normalize.normalized_wav_file(src, 0.95)
    assert second == first
    assert second.stat().st_mtime_ns == mtime  # not rewritten


def test_normalized_wav_file_passthrough_non_16bit(tmp_path):
    src = _write_wav(tmp_path / "wide.wav", 0.2, sampwidth=4)
    out = normalize.normalized_wav_file(src, 0.95)
    assert out == src  # unsupported width returned unchanged
