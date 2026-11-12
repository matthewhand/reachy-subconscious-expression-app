"""Per-wake-word voice pipelines: pipeline_map, speech_target, F5 chat TTS,
and the OpenAI Realtime session override."""

from __future__ import annotations

import json
import os
from unittest.mock import MagicMock

import numpy as np
import pytest

pytest.importorskip("fastrtc")

from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
)
from reachy_subconscious_expression_app.tts import speech_target as st
from reachy_subconscious_expression_app.wakewords import pipeline_map as pm


# --------------------------------------------------------------------- helpers
@pytest.fixture
def pipe_file(tmp_path, monkeypatch):
    p = tmp_path / "wake-pipelines.json"
    monkeypatch.setenv(pm.ENV_FILE, str(p))

    def write(doc):
        p.write_text(json.dumps(doc), encoding="utf-8")
        os.utime(p, None)
        return p

    return write


@pytest.fixture
def live_wake(monkeypatch):
    """Pretend the guardian switched the live persona to ``wake_id``."""
    def set_(wake_id):
        class _P:
            id = wake_id
        monkeypatch.setattr(
            "reachy_subconscious_expression_app.identity.personas.current_persona",
            lambda: _P(),
        )
    return set_


class DummyDeps:
    def __init__(self):
        self.head_wobbler = MagicMock()
        self.movement_manager = MagicMock()


class FakeStream:
    """httpx streaming-response stand-in."""

    def __init__(self, chunks, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}
        self._chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        pass

    async def aiter_bytes(self):
        for c in self._chunks:
            yield c

    async def aread(self):
        return b"".join(self._chunks)


def _pcm(n: int) -> bytes:
    return (np.arange(n, dtype=np.int16) % 200).tobytes()


async def _drain(handler):
    out = []
    while not handler.output_queue.empty():
        out.append(await handler.output_queue.get())
    return out


# ----------------------------------------------------------------- pipeline_map
def test_missing_file_is_default(pipe_file):
    assert pm.pipeline_for("alexa") == pm.WakePipeline()
    assert pm.pipeline_for(None) == pm.WakePipeline()


def test_entries_parse_and_normalise(pipe_file):
    pipe_file({
        "alexa": {"conversation": "local", "tts": "F5", "tts_voice": "Emilia"},
        "ok_nabu": {"tts": "audiocpp", "tts_model": "breeze"},
        "hey_mycroft": {"conversation": "openai", "realtime_model": "gpt-live-1"},
    })
    a = pm.pipeline_for("alexa")
    assert (a.conversation, a.tts, a.tts_voice) == ("local", "f5", "Emilia")
    # ok_nabu alias resolves to okay_nabu
    assert pm.pipeline_for("okay_nabu").tts_model == "breeze"
    assert pm.pipeline_for("hey_mycroft").realtime_model == "gpt-live-1"
    assert pm.pipeline_for("hey_luna").is_default()


def test_bad_values_dropped_not_fatal(pipe_file, caplog):
    pipe_file({
        "alexa": {"conversation": "telepathy", "tts": "f5", "bogus": 1},
        "hey_luna": "nope",
    })
    a = pm.pipeline_for("alexa")
    assert a.conversation is None and a.tts == "f5"
    assert pm.pipeline_for("hey_luna").is_default()


def test_corrupt_file_ignored(pipe_file, tmp_path):
    pipe_file({})
    (tmp_path / "wake-pipelines.json").write_text("{not json")
    assert pm.pipeline_for("alexa").is_default()


def test_edit_applies_without_restart(pipe_file):
    pipe_file({"alexa": {"tts": "f5"}})
    assert pm.pipeline_for("alexa").tts == "f5"
    pipe_file({"alexa": {"tts": "audiocpp", "tts_model": "breeze"}})
    assert pm.pipeline_for("alexa").tts == "audiocpp"


def test_current_pipeline_follows_persona(pipe_file, live_wake):
    pipe_file({"alexa": {"tts": "f5"}})
    live_wake("alexa")
    assert pm.current_pipeline().tts == "f5"
    live_wake("okay_nabu")
    assert pm.current_pipeline().is_default()


def test_realtime_key_never_falls_back_to_litellm_key(monkeypatch):
    monkeypatch.delenv("REACHY_OPENAI_REALTIME_KEY", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm")
    assert pm.realtime_key() is None
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-real")
    assert pm.realtime_key() == "sk-real"


# --------------------------------------------------------------- speech_target
def test_f5_stream_url_spellings():
    want = "http://pc:9091/v1/audio/speech/stream"
    for base in ("http://pc:9091", "http://pc:9091/", "http://pc:9091/v1",
                 "http://pc:9091/v1/audio/speech",
                 "http://pc:9091/v1/audio/speech/stream"):
        assert st.f5_stream_url(base) == want
    assert st.f5_stream_url(None) == ""
    assert st.f5_stream_url("") == ""


def test_f5_target_payload_and_auth(monkeypatch):
    monkeypatch.setenv("REACHY_F5_TTS_URL", "http://pc:9091")
    monkeypatch.setenv("REACHY_F5_TTS_KEY", "k3y")
    monkeypatch.delenv("REACHY_F5_TTS_VOICE", raising=False)
    monkeypatch.delenv("REACHY_F5_TTS_SPEED", raising=False)
    t = st.f5_target(pm.WakePipeline(tts="f5", tts_voice="Scarlett"))
    assert t.payload("hi") == {"input": "hi", "voice": "Scarlett"}
    assert t.headers()["Authorization"] == "Bearer k3y"
    assert t.sample_rate == 16000
    t2 = st.f5_target(pm.WakePipeline(tts="f5"))
    assert t2.voice == st.DEFAULT_F5_VOICE


def test_hub_payload_unchanged(monkeypatch):
    monkeypatch.delenv("REACHY_TTS_NETWORK_VOICE", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_SEED", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_REFERENCE_WAV", raising=False)
    monkeypatch.delenv("REACHY_TTS_NETWORK_REFERENCE_TEXT", raising=False)
    t = st.SpeechTarget(provider="audiocpp", url="u", model="breeze")
    body = t.payload("hi")
    assert body["model"] == "breeze"
    assert body["input"] == "hi"
    assert body["voice"] == "alloy"
    assert body["seed"] == 7
    assert t.payload("hi", "calm")["instructions"] == "calm"
    assert "Authorization" not in t.headers()


def test_targets_default_and_f5_with_fallback_and_cooldown(monkeypatch):
    monkeypatch.setenv("REACHY_F5_TTS_URL", "http://pc:9091")
    default = st.SpeechTarget(provider="audiocpp", url="hub", model="breeze")
    assert st.speech_targets(pm.WakePipeline(), default) == [default]
    f5 = st.speech_targets(pm.WakePipeline(tts="f5"), default)
    assert [t.provider for t in f5] == ["f5", "audiocpp"]
    health = st.F5Health()
    health.failed("boom")
    assert st.speech_targets(pm.WakePipeline(tts="f5"), default, health) == [default]


def test_f5_skipped_when_url_unset(monkeypatch):
    monkeypatch.delenv("REACHY_F5_TTS_URL", raising=False)
    default = st.SpeechTarget(provider="audiocpp", url="hub", model="breeze")
    assert st.speech_targets(pm.WakePipeline(tts="f5"), default) == [default]


def test_hub_model_override():
    default = st.SpeechTarget(provider="audiocpp", url="hub", model="breeze")
    (t,) = st.speech_targets(pm.WakePipeline(tts="audiocpp", tts_model="sanotts"), default)
    assert t.model == "sanotts" and t.url == "hub"


def test_f5_health_cooldown_expires():
    now = [100.0]
    h = st.F5Health(_now=lambda: now[0])
    h.failed("x")
    assert not h.available()
    now[0] += st.F5_COOLDOWN_S + 1
    assert h.available()


# ------------------------------------------------------- handler: F5 chat TTS
@pytest.fixture
def f5_env(monkeypatch):
    monkeypatch.setenv("REACHY_F5_TTS_URL", "http://pc:9091")
    monkeypatch.setenv("REACHY_F5_TTS_KEY", "k3y")
    monkeypatch.setenv("LOCAL_TTS_URL", "http://hub:18080/v1")
    monkeypatch.setenv("LOCAL_TTS_MODEL", "breeze")


@pytest.mark.asyncio
async def test_f5_wake_streams_raw_pcm_at_16k(pipe_file, live_wake, f5_env):
    pipe_file({"alexa": {"tts": "f5", "tts_voice": "Emilia"}})
    live_wake("alexa")
    h = LocalPipelineHandler(deps=DummyDeps())
    calls = []
    client = MagicMock()
    client.is_closed = False

    def stream(method, url, headers=None, json=None, timeout=None):
        calls.append((url, headers, json))
        return FakeStream(
            [_pcm(800), _pcm(800)],
            headers={"content-type": "audio/L16; rate=16000; channels=1",
                     "x-sample-rate": "16000"},
        )

    client.stream = stream
    h._http_client = client
    await h._stream_tts_sentence("Hello there.")
    url, headers, body = calls[0]
    assert url == "http://pc:9091/v1/audio/speech/stream"
    assert headers["Authorization"] == "Bearer k3y"
    assert body == {"input": "Hello there.", "voice": "Emilia"}
    frames = await _drain(h)
    assert frames and all(sr == 16000 for sr, _ in frames)
    assert sum(pcm.size for _, pcm in frames) == 1600


@pytest.mark.asyncio
async def test_default_wake_still_uses_hub(pipe_file, live_wake, f5_env):
    pipe_file({"alexa": {"tts": "f5"}})
    live_wake("okay_nabu")
    h = LocalPipelineHandler(deps=DummyDeps())
    urls = []
    client = MagicMock()
    client.is_closed = False

    def stream(method, url, headers=None, json=None, timeout=None):
        urls.append((url, json))
        return FakeStream([_pcm(480)], headers={"content-type": "audio/pcm"})

    client.stream = stream
    h._http_client = client
    await h._stream_tts_sentence("Hi.")
    assert urls[0][0] == "http://hub:18080/v1/audio/speech"
    assert urls[0][1]["model"] == "breeze"
    frames = await _drain(h)
    assert frames[0][0] == 24000


@pytest.mark.asyncio
async def test_f5_down_falls_back_to_hub_then_parks_f5(pipe_file, live_wake, f5_env):
    pipe_file({"alexa": {"tts": "f5"}})
    live_wake("alexa")
    h = LocalPipelineHandler(deps=DummyDeps())
    urls = []
    client = MagicMock()
    client.is_closed = False

    def stream(method, url, headers=None, json=None, timeout=None):
        urls.append(url)
        if "9091" in url:
            return FakeStream([b'{"error":"nope"}'], status=503)
        return FakeStream([_pcm(480)], headers={"content-type": "audio/pcm"})

    client.stream = stream
    h._http_client = client
    await h._stream_tts_sentence("One.")
    await h._stream_tts_sentence("Two.")
    # first sentence: f5 (503) then hub; second: f5 parked, hub only
    assert [("9091" in u) for u in urls] == [True, False, False]
    frames = await _drain(h)
    assert len(frames) == 2 and all(sr == 24000 for sr, _ in frames)


@pytest.mark.asyncio
async def test_hub_failure_without_f5_still_raises(pipe_file, live_wake, f5_env):
    live_wake("okay_nabu")
    h = LocalPipelineHandler(deps=DummyDeps())
    client = MagicMock()
    client.is_closed = False
    client.stream = lambda *a, **k: FakeStream([b"x"], status=500)
    h._http_client = client
    with pytest.raises(RuntimeError):
        await h._stream_tts_sentence("Hi.")


# --------------------------------------------- conv_manager OpenAI Realtime env
def _openai_env(monkeypatch):
    for k in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE", "MODEL_NAME",
              "CONVERSATION_BACKEND", "BACKEND_PROVIDER", "REACHY_OPENAI_REALTIME_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.example:8000/v1")
    monkeypatch.setenv("OPENAI_API_BASE", "http://llm.example:8000/v1")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")


def test_openai_wake_without_guard_ticket_never_switches_env(pipe_file, live_wake, monkeypatch):
    """Issue #71: the pipeline alone no longer opens OpenAI Realtime. Without
    an authorised realtime-guard ticket (enabled + armed + budget) the
    session stays on the robot-wide backend and the env is untouched."""
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.conversation import realtime_guard as rg
    rg._reset_for_tests()
    _openai_env(monkeypatch)
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-real")
    pipe_file({"hey_mycroft": {"conversation": "openai", "realtime_model": "gpt-live-1"}})
    live_wake("hey_mycroft")
    with cm.managed_hf_conv_session():
        assert os.environ["CONVERSATION_BACKEND"] == "local"
        assert os.environ["OPENAI_API_KEY"] == "sk-litellm"
    assert os.environ["OPENAI_API_KEY"] == "sk-litellm"
    assert "MODEL_NAME" not in os.environ


def test_openai_wake_without_key_keeps_robot_backend(pipe_file, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    _openai_env(monkeypatch)
    pipe_file({"hey_mycroft": {"conversation": "openai"}})
    live_wake("hey_mycroft")
    assert cm._apply_wake_openai_realtime() is False
    assert os.environ["CONVERSATION_BACKEND"] == "local"
    assert os.environ["OPENAI_API_KEY"] == "sk-litellm"


def test_local_wake_never_touches_openai_env(pipe_file, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    _openai_env(monkeypatch)
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-real")
    pipe_file({"hey_mycroft": {"conversation": "openai"}})
    live_wake("alexa")
    assert cm._apply_wake_openai_realtime() is False
    assert os.environ["OPENAI_API_KEY"] == "sk-litellm"
