"""Per-desire TTS stage-directions (M28 extension).

Contract under test: `MotionDesire.announce_instructions` rides the desire
through the queue and reaches the network TTS engine's `instructions`
payload field, with the documented precedence — explicit per-desire value >
global `REACHY_TTS_NETWORK_INSTRUCTIONS` env > prosody-derived default
(`REACHY_TTS_PROSODY_INSTRUCTIONS=0` disables the last tier). On-device
engines accept and ignore the kwarg.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core.schema import MotionDesire, Prosody
from reachy_subconscious_expression_app.tts.engines import (
    PROSODY_INSTRUCTIONS,
    resolve_instructions,
)


# ---- schema ---------------------------------------------------------------


def test_desire_defaults_to_no_instructions():
    d = MotionDesire(source="tool_call", intent="acknowledge")
    assert d.announce_instructions is None


def test_desire_round_trips_instructions_through_queue(tmp_path):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    q = DesiresQueue(path=tmp_path / "desires.jsonl")
    d = MotionDesire(
        source="tool_call", intent="alert",
        announce_text="Stand back!",
        announce_instructions="urgent, clipped, commanding",
    )
    q.enqueue(d)
    drained = q.drain()
    assert len(drained) == 1
    assert drained[0].announce_instructions == "urgent, clipped, commanding"


# ---- resolve_instructions precedence ---------------------------------------


@pytest.fixture()
def clean_env(monkeypatch):
    monkeypatch.delenv("REACHY_TTS_NETWORK_INSTRUCTIONS", raising=False)
    monkeypatch.delenv("REACHY_TTS_PROSODY_INSTRUCTIONS", raising=False)
    return monkeypatch


def test_explicit_wins_over_env_and_prosody(clean_env):
    clean_env.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "global direction")
    assert resolve_instructions("be sardonic", "warm") == "be sardonic"


def test_explicit_is_stripped(clean_env):
    assert resolve_instructions("  spaced out  ", None) == "spaced out"


def test_whitespace_explicit_falls_through(clean_env):
    clean_env.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "global direction")
    assert resolve_instructions("   ", "calm") == "global direction"


def test_env_wins_over_prosody(clean_env):
    clean_env.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "global direction")
    assert resolve_instructions(None, "energetic") == "global direction"


def test_prosody_derives_default(clean_env):
    assert resolve_instructions(None, "energetic") == PROSODY_INSTRUCTIONS["energetic"]


def test_every_prosody_literal_has_a_mapping(clean_env):
    # If a new Prosody value is added, it must get a stage-direction too.
    from typing import get_args
    for p in get_args(Prosody):
        assert p in PROSODY_INSTRUCTIONS, f"Prosody {p!r} has no stage-direction"
        assert resolve_instructions(None, p)


def test_prosody_tier_disabled_by_env(clean_env):
    clean_env.setenv("REACHY_TTS_PROSODY_INSTRUCTIONS", "0")
    assert resolve_instructions(None, "energetic") is None


def test_nothing_applies_returns_none(clean_env):
    clean_env.setenv("REACHY_TTS_PROSODY_INSTRUCTIONS", "0")
    assert resolve_instructions(None, None) is None


def test_unknown_prosody_returns_none(clean_env):
    assert resolve_instructions(None, "no-such-prosody") is None


# ---- network engine payload -------------------------------------------------


@pytest.fixture()
def network_env(monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "fake-key")
    monkeypatch.delenv("REACHY_TTS_NETWORK_INSTRUCTIONS", raising=False)
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)
    captured: dict = {}

    class _OK:
        content = b"RIFFFAKEWAVDATA"
        def raise_for_status(self):
            pass

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["json"] = json
        return _OK()

    import httpx
    monkeypatch.setattr(httpx, "post", fake_post)
    return monkeypatch, captured


def test_network_engine_sends_param_instructions(network_env):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    _, captured = network_env
    out = NetworkTTSEngine().synthesize_to_wav(
        "hello", instructions="whisper conspiratorially")
    assert out is not None
    assert captured["json"]["instructions"] == "whisper conspiratorially"


def test_network_engine_param_beats_env(network_env):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch, captured = network_env
    monkeypatch.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "global direction")
    NetworkTTSEngine().synthesize_to_wav("hello", instructions="per-call")
    assert captured["json"]["instructions"] == "per-call"


def test_network_engine_env_fallback_still_works(network_env):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    monkeypatch, captured = network_env
    monkeypatch.setenv("REACHY_TTS_NETWORK_INSTRUCTIONS", "global direction")
    NetworkTTSEngine().synthesize_to_wav("hello")
    assert captured["json"]["instructions"] == "global direction"


def test_network_engine_omits_field_when_unset(network_env):
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    _, captured = network_env
    NetworkTTSEngine().synthesize_to_wav("hello")
    assert "instructions" not in captured["json"]


def test_network_engine_cache_key_varies_with_instructions(network_env, tmp_path):
    """Same text, different stage-direction -> different waveform -> distinct file."""
    from reachy_subconscious_expression_app.tts.engines import NetworkTTSEngine
    eng = NetworkTTSEngine()
    a = eng.synthesize_to_wav("hello", instructions="shout")
    b = eng.synthesize_to_wav("hello", instructions="whisper")
    assert a is not None and b is not None
    assert a != b


def test_on_device_engines_accept_and_ignore_kwarg(monkeypatch, tmp_path):
    """The protocol grew the kwarg; espeak must tolerate it unchanged."""
    import reachy_subconscious_expression_app.tts.engines as eng_mod
    monkeypatch.setattr(eng_mod, "_out_dir", lambda: tmp_path)
    calls = {}

    def fake_run(args, **kw):
        calls["args"] = args
        Path(args[args.index("-w") + 1]).write_bytes(b"WAV")
        class _RC:
            returncode = 0
            stderr = ""
        return _RC()

    monkeypatch.setattr(eng_mod.subprocess, "run", fake_run)
    out = eng_mod.EspeakEngine().synthesize_to_wav(
        "hi", instructions="ignored by espeak")
    assert out is not None
    # The stage-direction must NOT leak into the espeak argv.
    assert "ignored by espeak" not in " ".join(calls["args"])


# ---- executor threading ------------------------------------------------------


def _spy_engine(record: dict):
    class _SpyEngine:
        engine_id = "network"

        def is_available(self):
            return True

        def synthesize_to_wav(self, text, voice=None, instructions=None):
            record["text"] = text
            record["instructions"] = instructions
            return None  # no wav — keeps the test off the audio path

    return _SpyEngine()


def test_executor_threads_explicit_instructions(monkeypatch, clean_env):
    from unittest.mock import MagicMock
    import reachy_subconscious_expression_app.subconscious.motion_executor as me

    record: dict = {}
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("network", _spy_engine(record)),
    )
    monkeypatch.setattr(me, "_speak", lambda *a, **kw: None)

    d = MotionDesire(
        source="tool_call", intent="alert", prosody="serious",
        announce_text="Intruder detected.",
        announce_instructions="urgent and loud",
    )
    me.execute_desire(d, MagicMock(), MagicMock(), tts_only=True)
    assert record["instructions"] == "urgent and loud"


def test_executor_derives_from_prosody_when_unset(monkeypatch, clean_env):
    from unittest.mock import MagicMock
    import reachy_subconscious_expression_app.subconscious.motion_executor as me

    record: dict = {}
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("network", _spy_engine(record)),
    )
    monkeypatch.setattr(me, "_speak", lambda *a, **kw: None)

    d = MotionDesire(
        source="tool_call", intent="alert", prosody="serious",
        announce_text="Intruder detected.",
    )
    me.execute_desire(d, MagicMock(), MagicMock(), tts_only=True)
    assert record["instructions"] == PROSODY_INSTRUCTIONS["serious"]
