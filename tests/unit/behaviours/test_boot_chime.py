"""Boot chime — default ON, persistent on/off file, self-contained WAV tone."""

from __future__ import annotations

import wave

import pytest

from reachy_subconscious_expression_app.behaviours import boot_chime


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(boot_chime, "BOOT_CHIME_FILE", tmp_path / "boot-chime")
    monkeypatch.setattr(boot_chime, "_CHIME_WAV", tmp_path / "chime.wav")


def test_default_on_when_missing():
    assert boot_chime.enabled() is True


def test_set_roundtrip():
    boot_chime.set_enabled(False)
    assert boot_chime.enabled() is False
    assert boot_chime.BOOT_CHIME_FILE.read_text().strip() == "off"
    boot_chime.set_enabled(True)
    assert boot_chime.enabled() is True
    assert boot_chime.BOOT_CHIME_FILE.read_text().strip() == "on"


@pytest.mark.parametrize("tok", ["off", "0", "false", "no", "OFF"])
def test_off_synonyms(tok):
    boot_chime.BOOT_CHIME_FILE.write_text(tok)
    assert boot_chime.enabled() is False


def test_garbage_defaults_on():
    boot_chime.BOOT_CHIME_FILE.write_text("banana")
    assert boot_chime.enabled() is True


def test_ensure_chime_wav_generates_playable_mono_wav():
    p = boot_chime.ensure_chime_wav()
    assert p.exists()
    with wave.open(str(p)) as w:
        assert w.getnchannels() == 1
        assert w.getsampwidth() == 2
        assert w.getframerate() == boot_chime._RATE
        assert w.getnframes() > 0  # non-empty audio
