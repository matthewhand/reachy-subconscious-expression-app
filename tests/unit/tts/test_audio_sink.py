"""M62 — pluggable TTS audio sink: aplay default + media routing."""

from __future__ import annotations

import subprocess
import wave
from unittest.mock import MagicMock

import numpy as np
import pytest

from reachy_subconscious_expression_app.tts import audio_sink, normalize
from reachy_subconscious_expression_app.tts.audio_sink import (
    AplayAudioSink,
    MediaAudioSink,
    _MediaPlayback,
    get_sink,
    reset_sink,
    set_sink,
)


@pytest.fixture(autouse=True)
def _clean_sink():
    reset_sink()
    yield
    reset_sink()


@pytest.fixture(autouse=True)
def _isolate_normalize(tmp_path, monkeypatch):
    """Redirect the normalize toggle to a tmp file (default OFF) so these
    tests never read the real persistent config."""
    monkeypatch.setattr(normalize, "NORMALIZE_FILE", tmp_path / "norm.json")


def _write_wav(path, *, rate=16000, n=1600, channels=1, sampwidth=2):
    data = (np.sin(np.linspace(0, 6.28, n)) * 1000).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(sampwidth)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return path


# ---- registry -------------------------------------------------------------

def test_default_sink_is_aplay():
    assert isinstance(get_sink(), AplayAudioSink)


def test_set_and_reset_sink():
    media = MediaAudioSink(MagicMock())
    set_sink(media)
    assert get_sink() is media
    reset_sink()
    assert isinstance(get_sink(), AplayAudioSink)


# ---- AplayAudioSink -------------------------------------------------------

def test_aplay_blocking_invokes_subprocess_run(monkeypatch, tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    sink = AplayAudioSink(device="plug:test_dev")
    assert sink.play_blocking(wav) is True
    assert calls[0][:4] == ["aplay", "-q", "-D", "plug:test_dev"]


def test_aplay_blocking_returns_false_on_nonzero(monkeypatch, tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "boom"),
    )
    assert AplayAudioSink(device="d").play_blocking(wav) is False


def test_aplay_async_returns_popen(monkeypatch, tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    sentinel = object()
    seen = []

    def fake_popen(cmd, **kw):
        seen.append(cmd)
        return sentinel

    monkeypatch.setattr(subprocess, "Popen", fake_popen)
    handle = AplayAudioSink(device="d").play_async(wav)
    assert handle is sentinel
    assert seen[0][:4] == ["aplay", "-q", "-D", "d"]


# ---- MediaAudioSink -------------------------------------------------------

class _FakeMedia:
    def __init__(self, out_rate=24000):
        self._out_rate = out_rate
        self.pushed = []
        self.cleared = 0

    def get_output_audio_samplerate(self):
        return self._out_rate

    def push_audio_sample(self, samples):
        self.pushed.append(samples)

    class _Audio:
        def __init__(self, outer):
            self._outer = outer

        def clear_player(self):
            self._outer.cleared += 1

    @property
    def audio(self):
        return _FakeMedia._Audio(self)


class _FakeReachy:
    def __init__(self, media):
        self.media = media


def test_media_play_blocking_pushes_pcm(monkeypatch, tmp_path):
    wav = _write_wav(tmp_path / "a.wav", rate=16000, n=1600)
    media = _FakeMedia(out_rate=24000)
    reachy = _FakeReachy(media)
    # Don't actually sleep for the clip duration.
    monkeypatch.setattr(audio_sink.time, "sleep", lambda s: None)
    sink = MediaAudioSink(reachy)
    assert sink.play_blocking(wav) is True
    assert len(media.pushed) == 1
    # 1600 @16k resampled to 24k -> 2400 samples.
    assert media.pushed[0].shape[0] == 2400


def _quiet_wav(path, *, rate=16000, n=1600, amp=0.04):
    data = (np.sin(np.linspace(0, 6.28, n)) * amp * 32767).astype(np.int16)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(data.tobytes())
    return path


def test_media_normalize_off_leaves_quiet_pcm(tmp_path):
    # Default OFF — a quiet clip is pushed at its original (low) peak.
    wav = _quiet_wav(tmp_path / "q.wav", amp=0.04)
    media = _FakeMedia(out_rate=16000)  # equal rate -> no resample
    sink = MediaAudioSink(_FakeReachy(media))
    assert sink.play_blocking(wav) is True
    assert float(np.max(np.abs(media.pushed[0]))) < 0.1


def test_media_normalize_on_boosts_pcm_to_target(tmp_path):
    normalize.set_config(enabled=True, target=0.95)
    wav = _quiet_wav(tmp_path / "q.wav", amp=0.04)
    media = _FakeMedia(out_rate=16000)  # equal rate -> peak preserved
    sink = MediaAudioSink(_FakeReachy(media))
    assert sink.play_blocking(wav) is True
    assert float(np.max(np.abs(media.pushed[0]))) == pytest.approx(0.95, abs=2e-3)


def test_aplay_normalize_on_routes_through_normalized_wav(monkeypatch, tmp_path):
    normalize.set_config(enabled=True, target=0.95)
    wav = _quiet_wav(tmp_path / "q.wav", amp=0.04)
    played = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: played.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    assert AplayAudioSink(device="d").play_blocking(wav) is True
    played_path = played[0][-1]
    assert played_path != str(wav)  # a normalized sibling, not the original
    with wave.open(played_path, "rb") as w:
        data = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16).astype(np.float32) / 32768.0
    assert float(np.max(np.abs(data))) == pytest.approx(0.95, abs=2e-3)


def test_aplay_normalize_off_plays_original(monkeypatch, tmp_path):
    wav = _quiet_wav(tmp_path / "q.wav", amp=0.04)
    played = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda cmd, **kw: played.append(cmd) or subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    assert AplayAudioSink(device="d").play_blocking(wav) is True
    assert played[0][-1] == str(wav)  # untouched when toggle OFF


def test_media_play_async_returns_handle(tmp_path):
    wav = _write_wav(tmp_path / "a.wav")
    media = _FakeMedia()
    sink = MediaAudioSink(_FakeReachy(media))
    handle = sink.play_async(wav)
    assert isinstance(handle, _MediaPlayback)
    assert len(media.pushed) == 1


def test_media_play_blocking_returns_false_on_error(tmp_path):
    sink = MediaAudioSink(_FakeReachy(_FakeMedia()))
    assert sink.play_blocking(tmp_path / "missing.wav") is False


# ---- _MediaPlayback handle (Popen-shaped) --------------------------------

def test_media_playback_poll_then_complete(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(audio_sink.time, "monotonic", lambda: t[0])
    pb = _MediaPlayback(_FakeReachy(_FakeMedia()), duration_s=1.0)
    assert pb.poll() is None
    t[0] = 101.5  # past deadline
    assert pb.poll() == 0


def test_media_playback_wait_times_out(monkeypatch):
    t = [100.0]
    monkeypatch.setattr(audio_sink.time, "monotonic", lambda: t[0])
    monkeypatch.setattr(audio_sink.time, "sleep", lambda s: None)
    pb = _MediaPlayback(_FakeReachy(_FakeMedia()), duration_s=10.0)
    with pytest.raises(subprocess.TimeoutExpired):
        pb.wait(timeout=0)


def test_media_playback_kill_flushes(monkeypatch):
    media = _FakeMedia()
    pb = _MediaPlayback(_FakeReachy(media), duration_s=10.0)
    pb.kill()
    assert pb.poll() == 0
    assert media.cleared == 1
