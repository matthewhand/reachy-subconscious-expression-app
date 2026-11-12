"""Phase 2 production policy: system capability voice vs persona resolve.

Drives shipped entry points under isolated persona/voice/gate files.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from reachy_subconscious_expression_app.identity import personas as pers
from reachy_subconscious_expression_app.tts import announce_policy as pol
from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import gate as tts_gate
from reachy_subconscious_expression_app.tts import speak as tts_speak
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian


@pytest.fixture
def iso(tmp_path, monkeypatch):
    monkeypatch.setattr(pers, "CURRENT_PERSONA_FILE_DEFAULT", tmp_path / "cur-persona.txt")
    monkeypatch.delenv("REACHY_CURRENT_PERSONA_FILE", raising=False)
    monkeypatch.delenv("REACHY_TTS_VOICE", raising=False)
    monkeypatch.delenv("REACHY_TTS_ENGINE", raising=False)
    monkeypatch.setattr(eng, "VOICE_CONFIG_FILE", tmp_path / "tts-voice.txt")
    monkeypatch.setattr(eng, "ENGINE_CONFIG_FILE", tmp_path / "tts-engine.txt")
    gate_file = tmp_path / "tts-enabled"
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", gate_file)
    # Fail closed for product default: ensure no leftover ON from other tests
    if gate_file.exists():
        gate_file.unlink()
    tts_gate.set_enabled(False)
    monkeypatch.setattr(eng, "network_configured", lambda: False)
    yield tmp_path


def _non_default_persona():
    d = pers.default_persona()
    for p in pers.list_personas():
        if p.voice and p.voice != d.voice:
            return p
    pytest.skip("need a second persona with a distinct voice")


# ---- criterion 1: persona switch ----------------------------------------

def test_persona_switch_updates_voice_file_not_gate(iso):
    target = _non_default_persona()
    out = pers.set_current_persona(target.name)
    assert out.voice == target.voice
    assert eng.read_voice_selection() == target.voice
    assert tts_gate.enabled() is False
    # Gate file may exist as explicit "off" from isolation; never flipped to on
    if tts_gate.ENABLED_FILE.exists():
        assert tts_gate.ENABLED_FILE.read_text().strip().lower() in ("off", "0", "false", "no")
    # engine file not created by persona switch
    assert not eng.ENGINE_CONFIG_FILE.exists()


def test_resolve_piper_follows_persona_after_switch(iso):
    target = _non_default_persona()
    pers.set_current_persona(target.name)
    # file is set; resolve should still equal persona voice
    got = eng.resolve_announce_voice(engine_id="piper", explicit=None)
    assert got == target.voice


# ---- criterion 2: loud notify / speak + gate ----------------------------

def test_loud_notify_desire_has_null_voice_then_resolve_persona(iso, monkeypatch):
    """Drainer loud path leaves announce_voice=None; resolve maps persona."""
    from reachy_subconscious_expression_app.notifications import drainer as dr
    from reachy_subconscious_expression_app.notifications.models import (
        NotificationRequest,
        NotificationClassification,
    )

    target = _non_default_persona()
    pers.set_current_persona(target.name)
    tts_gate.set_enabled(True)

    # Disable LLM interpret / intro noise for a pure content desire
    monkeypatch.setattr(dr, "_resolve_intro_flag", lambda *a, **k: False)
    monkeypatch.setattr(
        dr, "_build_content_primitive_sequence",
        lambda req, classified, body_prim=None: [body_prim] if body_prim else [],
    )
    # interpret_mode via package helper
    monkeypatch.setattr(dr, "_pkg", lambda: type("P", (), {
        "interpret_mode_active": staticmethod(lambda: False),
        "batch_summary_llm_active": staticmethod(lambda: False),
    })())
    from reachy_subconscious_expression_app.expression.primitives import (
        Primitive, PrimitiveRegistry,
    )
    reg = PrimitiveRegistry(
        dances={},
        emotions={"thoughtful1": Primitive("emotion", "thoughtful1", "t", 1.0)},
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitives.default_registry",
        lambda: reg,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.expression.primitive_tags.primitives_for",
        lambda cat: ["thoughtful1"],
    )

    req = NotificationRequest(
        message="Kitchen smoke alarm",
        urgency="critical",
        source="ha.smoke",
        voice=None,
        intro=False,
    )
    classified = NotificationClassification(
        urgency="critical",
        intent="alert",
        prosody="serious",
        mood_category="curious",
        spoken_announcement="Smoke in the kitchen.",
    )
    desires = dr._build_desire_from_notification(req, classified)
    content = [d for d in desires if d.announce_text]
    assert content, "loud path must produce announce_text"
    d = content[0]
    assert d.announce_voice is None  # no sender pin → shared resolve
    assert d.announce_engine == dr.DEFAULT_CONTENT_ENGINE
    # Shared resolve is what the executor/speak use
    eff = eng.resolve_announce_voice(
        engine_id=d.announce_engine or "piper", explicit=d.announce_voice,
    )
    assert eff == target.voice


def test_speak_suppressed_when_gate_off(iso):
    tts_gate.set_enabled(False)
    # Real speak entry — must not synth/play when gate off
    assert tts_speak("phase2-silent-check") is False


def test_speak_resolves_persona_when_gate_on(iso, monkeypatch):
    target = _non_default_persona()
    pers.set_current_persona(target.name)
    tts_gate.set_enabled(True)
    captured: dict[str, Any] = {}

    class FakeEng:
        engine_id = "piper"
        def is_available(self):
            return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            captured["voice"] = voice
            captured["text"] = text
            return None  # force no play path after resolve

    monkeypatch.setitem(eng.ENGINES, "piper", FakeEng())
    monkeypatch.setattr(eng, "get_engine", lambda override=None: ("piper", FakeEng()))
    # speak will try espeak fallback when wav None — stub that too
    monkeypatch.setattr(
        eng, "EspeakEngine",
        lambda: type("E", (), {
            "engine_id": "espeak",
            "is_available": lambda self: True,
            "synthesize_to_wav": lambda self, t, voice=None, instructions=None: None,
        })(),
    )
    tts_speak("hello-phase2")
    assert captured.get("voice") == target.voice


# ---- criterion 3: system capability policy ------------------------------

def test_system_capability_voice_is_default_not_current(iso):
    target = _non_default_persona()
    default = pers.default_persona()
    assert target.voice != default.voice
    pers.set_current_persona(target.name)
    assert pol.system_capability_announce_voice() == default.voice
    # current persona is target, but system policy stays default
    assert pers.current_persona().voice == target.voice


def test_enqueue_announce_desire_uses_system_policy(iso):
    """Guardian system lines use default persona even when current differs."""
    target = _non_default_persona()
    default = pers.default_persona()
    pers.set_current_persona(target.name)

    queue = DesiresQueue(path=iso / "desires.jsonl")
    g = Guardian(state=StateMachine(initial=State.IDLE), queue=queue)
    g._enqueue_announce_desire("Reachy online for tests.", reason="boot")
    items = queue.drain() if hasattr(queue, "drain") else None
    # DesiresQueue may use different read API
    if items is None:
        from pathlib import Path
        import json
        lines = (iso / "desires.jsonl").read_text().strip().splitlines()
        desires = [json.loads(ln) for ln in lines if ln.strip()]
        assert desires
        last = desires[-1]
        assert last.get("announce_text")
        assert last.get("announce_voice") == default.voice
        assert last.get("announce_voice") != target.voice
    else:
        assert items
        last = items[-1]
        assert last.announce_voice == default.voice
        assert last.announce_voice != target.voice
