"""Listening master switch — default ON, persistent on/off file, fail-safe."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import listening


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")


def test_default_on_when_missing():
    assert listening.enabled() is True


def test_set_roundtrip():
    listening.set_enabled(False)
    assert listening.enabled() is False
    assert listening.LISTENING_FILE.read_text().strip() == "off"
    listening.set_enabled(True)
    assert listening.enabled() is True
    assert listening.LISTENING_FILE.read_text().strip() == "on"


@pytest.mark.parametrize("tok", ["off", "0", "false", "no", "OFF"])
def test_off_synonyms(tok):
    listening.LISTENING_FILE.write_text(tok)
    assert listening.enabled() is False


def test_garbage_defaults_on():
    """Fail-safe: anything that isn't an explicit off-token keeps listening."""
    listening.LISTENING_FILE.write_text("banana")
    assert listening.enabled() is True
