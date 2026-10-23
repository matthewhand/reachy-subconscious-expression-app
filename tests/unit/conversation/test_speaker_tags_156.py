"""Issue #156 — moss-diarize speaker tags reach the LLM, not TTS/filter.

TDD: keep [Sxx] in the user message; strip timestamps; strip tags for the
#155 noise filter, barge-in, TTS, and log previews. System prompt and tool
descriptions explain that labels are anonymous and reset each clip.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import logging
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import barge_policy as bp
from reachy_subconscious_expression_app.conversation import remote_stt
from reachy_subconscious_expression_app.conversation import transcript_hygiene as hy
from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        return
    except Exception:
        pass

    class AdditionalOutputs:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    fr = types.ModuleType("fastrtc")
    fr.AdditionalOutputs = AdditionalOutputs
    root = types.ModuleType("reachy_mini_conversation_app")
    ch = types.ModuleType("reachy_mini_conversation_app.conversation_handler")

    class ConversationHandler:
        def __init__(self, *a, **k):
            pass

    ch.ConversationHandler = ConversationHandler
    ch.AudioFrame = ch.HandlerOutput = ch.QueueItem = object
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    ct = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    ct.ToolDependencies = object
    ct.ALL_TOOLS = {}
    ct.ALL_TOOL_SPECS = []
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


class _FakeTTS:
    status_code = 200
    headers = {"content-type": "application/octet-stream"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 32


class _FakeLLM:
    status_code = 200
    headers = {"x-litellm-model-id": "test-model-id"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"delta": {"content": "Hi."}}]})
        yield "data: [DONE]"


# ---- polish / config ----------------------------------------------------


def test_default_stt_model_stays_until_switched(monkeypatch):
    monkeypatch.delenv(remote_stt.MODEL_ENV, raising=False)
    assert remote_stt.remote_model() == "whisper-1"


def test_moss_diarize_alias_is_selectable(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    assert remote_stt.remote_model() == "moss-diarize"
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss_transcribe_diarize")
    assert remote_stt.remote_model() == "moss_transcribe_diarize"


def test_no_hardcoded_stt_hosts(monkeypatch):
    src = inspect.getsource(remote_stt)
    assert "10.0." not in src
    assert "/home/" not in src


def test_polish_keeps_speaker_tags_strips_timestamps():
    assert remote_stt.polish_transcript(
        "[0.07][S01] hello there  [S02]hi, how are you[1.44]"
    ) == "[S01] hello there [S02] hi, how are you"


def test_polish_untagged_transcript_is_unchanged():
    assert remote_stt.polish_transcript("hello there") == "hello there"


def test_polish_still_fixes_name_mishearings():
    assert remote_stt.polish_transcript(
        "[0.07][S01] Hey Riki.[1.44]"
    ) == "[S01] Hey Reachy."


def test_speaker_count_per_clip():
    assert remote_stt.speaker_count("[S01] hi [S02] hey [S01] again") == 2
    assert remote_stt.speaker_count("plain hello") == 0
    assert remote_stt.speaker_count("") == 0


# ---- noise / barge / preview strip tags ---------------------------------


def test_tagged_sniff_is_still_noise():
    assert hy.is_noise_or_filler_transcript("[S01] [sniff]") is True
    assert hy.is_noise_or_filler_transcript("[S01] Okay.") is True
    assert hy.is_noise_or_filler_transcript("[S01] Hello there friend.") is False


def test_barge_in_strips_tags_before_accept():
    pol = bp.BargePolicy(bp.BargeConfig())
    assert pol.accept_transcript("[S01] [sniff]", now=50, last_barge_ts=0)[0] is False
    assert pol.accept_transcript("[S01] wait Reachy please", now=50, last_barge_ts=0)[0] is True


def test_preview_strips_speaker_tags(lp):
    preview = lp._preview_transcript("[S01] Hello there friend", limit=24)
    assert "[S01]" not in preview
    assert "S01" not in preview


# ---- LLM path -----------------------------------------------------------


@pytest.mark.asyncio
async def test_tagged_transcript_reaches_llm_messages(lp):
    h = _handler(lp)
    payloads: list[dict] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                payloads.append(kwargs.get("json") or {})
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    tagged = "[S01] hello there [S02] hi, how are you"
    await h._respond_to_transcript(tagged)
    assert h.conversation_history
    assert h.conversation_history[0]["content"] == tagged
    assert payloads
    users = [m for m in payloads[0].get("messages", []) if m.get("role") == "user"]
    assert users
    assert "[S01]" in users[0]["content"]
    assert "[S02]" in users[0]["content"]
    sys_msg = payloads[0]["messages"][0]["content"]
    assert "anonymous" in sys_msg.lower()
    assert "reset" in sys_msg.lower()
    tools = payloads[0].get("tools") or []
    if tools:
        blob = json.dumps(tools).lower()
        assert "anonymous" in blob or "speaker" in blob


def test_system_prompt_has_speaker_tag_guidance(lp):
    text = lp.LocalPipelineHandler._get_instructions(_handler(lp))
    low = text.lower()
    assert "[s01]" in low or "speaker" in low
    assert "anonymous" in low
    assert "reset" in low
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in low


def test_tool_descriptions_mention_anonymous_tags(lp):
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    try:
        tool = SetModeTool()
        core.ALL_TOOLS = {tool.name: tool}
        core.ALL_TOOL_SPECS = [tool.spec()]
        tools = lp.installed_chat_tools()
        blob = json.dumps(tools).lower()
        assert tools
        assert "anonymous" in blob or "[s01]" in blob
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


# ---- TTS sanitize -------------------------------------------------------


@pytest.mark.asyncio
async def test_tts_strips_speaker_tags(lp):
    h = _handler(lp)
    sent: list[str] = []

    async def spy(sentence, gen=None, target=None):
        sent.append(sentence)

    h._stream_tts_to = spy
    await h._stream_tts_sentence("[S01] Hello there.")
    await h._stream_tts_sentence("Hi S02, I'm Reachy.")
    assert sent
    joined = " ".join(sent)
    assert "[S01]" not in joined
    assert "S01" not in joined
    assert "S02" not in joined
    assert "Hello there" in joined
    assert "Reachy" in joined


# ---- timing log ---------------------------------------------------------


@pytest.mark.asyncio
async def test_timing_line_records_backend_and_speaker_count(lp, caplog):
    h = _handler(lp)
    h._last_stt_backend = "primary"
    h._begin_turn_latency()
    h._turn_lat.mark_stt("primary", speakers=2)

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM()
            return _FakeTTS()

    h._http_client = _Rec()
    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        await h._run_llm_and_tts("[S01] hello [S02] hi")
    lines = [r.message for r in caplog.records
             if "Local pipeline turn " in r.message and "turn_id=" in r.message]
    assert lines
    line = lines[0]
    assert "backend=" in line
    assert "speakers=2" in line
    assert "[S01]" not in line
    assert "hello [S02]" not in line


def test_roadmap_note_exists_without_embedding_code():
    src = inspect.getsource(remote_stt)
    assert "ECAPA" in src or "WeSpeaker" in src
    assert "def ecapa" not in src.lower()
    assert "def wespeaker" not in src.lower()
