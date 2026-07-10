"""Voice unification Phase 1 — read-only matrix builder."""

from __future__ import annotations

from reachy_subconscious_expression_app.tts import voice_matrix as vm
from reachy_subconscious_expression_app.tts import gate as tts_gate


def test_build_voice_matrix_shape(monkeypatch, tmp_path):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    tts_gate.set_enabled(False)
    m = vm.build_voice_matrix()
    assert m["phase"] == "2-persona-switch-voice-defaults"
    assert "persona" in m and "announcement_tts" in m and "conversation" in m
    assert m["announcement_tts"]["gate_enabled"] is False
    assert m["parity"] == "gate_off"
    assert "stacks not compared" in m["parity_label"]
    assert m["conversation"]["stack"] == "realtime_session"
    assert "honesty" in m


def test_build_voice_matrix_gate_on_does_not_claim_chat_parity(monkeypatch, tmp_path):
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    tts_gate.set_enabled(True)
    m = vm.build_voice_matrix()
    assert m["announcement_tts"]["gate_enabled"] is True
    # Even if ids match, we never claim conversation realtime parity in Phase 1.
    assert m["parity"] in ("announce_ids_match", "mismatch_or_unknown")
    note = m["conversation"]["note"].lower()
    assert "realtime" in note or "chat" in note
