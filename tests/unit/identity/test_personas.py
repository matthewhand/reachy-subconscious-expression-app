"""M26 — TDD-style contract tests for the persona registry."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.identity.personas import (
    NAME_TO_PERSONA,
    PERSONAS,
    WAKE_TO_PERSONA,
    default_persona,
    list_personas,
    persona_by_name,
    persona_for_wake,
)
from reachy_subconscious_expression_app.tts.engines import PIPER_VOICES
from reachy_subconscious_expression_app.expression.primitive_tags import TAGS


def test_eight_personas():
    assert len(PERSONAS) == 8


def test_every_persona_has_required_fields():
    for p in PERSONAS:
        assert p.id
        assert p.name
        assert p.voice
        assert p.attitude
        assert p.wake_emotion
        assert p.description


def test_every_persona_voice_is_in_piper_pool():
    for p in PERSONAS:
        assert p.voice in PIPER_VOICES, f"{p.name} voice {p.voice!r} not in PIPER_VOICES"


def test_every_persona_wake_emotion_is_tagged_primitive():
    for p in PERSONAS:
        assert p.wake_emotion in TAGS, f"{p.name} wake_emotion {p.wake_emotion!r} not in primitive_tags"


def test_persona_for_wake_returns_correct_mapping():
    assert persona_for_wake("okay_nabu").name == "Nabu"
    assert persona_for_wake("hey_luna").name == "Luna"
    assert persona_for_wake("alexa").name == "Lex"


def test_persona_for_unknown_wake_returns_none():
    assert persona_for_wake("not_a_real_wake") is None


def test_persona_by_name_is_case_insensitive():
    assert persona_by_name("Nabu").id == "okay_nabu"
    assert persona_by_name("nabu").id == "okay_nabu"
    assert persona_by_name("BORIS").id == "hey_monster"


def test_persona_by_name_unknown_returns_none():
    assert persona_by_name("notapersona") is None


def test_default_persona_is_nabu():
    assert default_persona().name == "Nabu"


def test_list_personas_returns_a_copy():
    a = list_personas()
    a.append("not a persona")
    b = list_personas()
    assert "not a persona" not in b


def test_each_persona_has_unique_voice():
    """Different voice per persona keeps the audio identities distinct."""
    voices = [p.voice for p in PERSONAS]
    assert len(voices) == len(set(voices)), f"voices not unique: {voices}"


def test_each_persona_has_unique_name():
    names = [p.name for p in PERSONAS]
    assert len(names) == len(set(names))


def test_every_persona_attitude_mentions_their_name():
    """Sanity-check the system-prompt fragment includes the persona's name."""
    for p in PERSONAS:
        assert p.name in p.attitude, f"{p.name} attitude doesn't reference the name"
