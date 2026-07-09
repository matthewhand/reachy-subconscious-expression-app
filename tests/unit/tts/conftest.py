"""Unit TTS suite: enable the WIP master gate so speak()/engine tests exercise
the real synthesis path. Default-off is covered by test_tts_enabled.py."""

from __future__ import annotations

import pytest

import reachy_subconscious_expression_app.tts.gate as tts_gate


@pytest.fixture(autouse=True)
def _enable_tts_for_unit_suite(tmp_path, monkeypatch):
    p = tmp_path / "tts-enabled"
    p.write_text("on")
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", p)
