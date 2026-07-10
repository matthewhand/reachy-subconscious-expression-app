"""Phase 2A: persona switch updates announce voice file; gate untouched."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.identity import personas as pers
from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import gate as tts_gate


@pytest.fixture
def _iso(tmp_path, monkeypatch):
    monkeypatch.setattr(pers, "CURRENT_PERSONA_FILE_DEFAULT", tmp_path / "cur-persona.txt")
    monkeypatch.delenv("REACHY_CURRENT_PERSONA_FILE", raising=False)
    monkeypatch.setattr(eng, "VOICE_CONFIG_FILE", tmp_path / "tts-voice.txt")
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    yield tmp_path


def test_set_current_persona_writes_announce_voice(_iso):
    # Pick a non-default persona if available
    names = [p.name for p in pers.list_personas()]
    assert names
    target = None
    for p in pers.list_personas():
        if p.voice and p.voice != "en_US-lessac-low":
            target = p
            break
    if target is None:
        target = pers.list_personas()[0]
    out = pers.set_current_persona(target.name)
    assert out.name == target.name
    assert eng.VOICE_CONFIG_FILE.exists()
    assert eng.VOICE_CONFIG_FILE.read_text().strip() == target.voice
    assert eng.read_voice_selection() == target.voice
    # Gate still default OFF (missing file)
    assert tts_gate.enabled() is False


def test_set_current_persona_does_not_enable_gate(_iso):
    p = pers.list_personas()[0]
    pers.set_current_persona(p.name)
    assert not tts_gate.ENABLED_FILE.exists()
    assert tts_gate.enabled() is False
