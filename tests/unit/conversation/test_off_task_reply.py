"""Reply-level off-task guard: do not speak JSON / dedup / boilerplate.

TDD. This is not the PR #182 TTS sanitizer — it decides whether a
finished model reply is speakable, retries once, else a neutral line.
"""
from __future__ import annotations

import importlib
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation.off_task_reply import (
    NEUTRAL_LINE,
    is_off_task_reply,
    should_hold_speech,
)

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"

DEDUP_BLOB = (
    '{"is_duplicate": false, "uuid": null, '
    '"summary": "A location where Juniper the robin lives, '
    'situated beside a river."}'
)
EMBODIMENT_DENIAL = (
    "I'm just an AI assistant without a physical robot body "
    "and can't literally power down."
)
STAGE_DIRECTION = "*puts down the tiny sunglasses and stretches*"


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


class _FakeLLM:
    def __init__(self, lines, status_code=200):
        self.status_code = status_code
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aread(self):
        return b"err"

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class _FakeTTS:
    status_code = 200

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 48


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


def _content_stream(text: str) -> list[str]:
    return [
        _sse({"choices": [{"delta": {"content": text}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]


def test_json_object_and_array_are_off_task():
    assert is_off_task_reply(DEDUP_BLOB) is True
    assert is_off_task_reply('["ok"]') is True
    assert is_off_task_reply('{"ok": true}') is True


def test_dedup_payload_shape_is_off_task_even_if_wrapped():
    wrapped = f"Here you go: {DEDUP_BLOB}"
    assert is_off_task_reply(wrapped) is True


def test_embodiment_denial_and_stage_direction_are_off_task():
    assert is_off_task_reply(EMBODIMENT_DENIAL) is True
    assert is_off_task_reply(STAGE_DIRECTION) is True


def test_ordinary_spoken_reply_is_not_off_task():
    assert is_off_task_reply("Okay, I'll rest now.") is False
    assert is_off_task_reply("Hi, I'm Reachy.") is False
    assert is_off_task_reply("") is False


def test_guard_must_not_flag_normal_cant_sleep_replies():
    """Substring 'ai' / bare 'body' must not swallow ordinary speech."""
    for line in (
        "I can't sleep yet, wait a moment.",
        "I cannot rest again until the update finishes.",
        "Sorry, I can't sleep with my body tilted like this.",
        "[laughs] Sure thing.",
    ):
        assert is_off_task_reply(line) is False, line


def test_should_hold_speech_only_for_json_or_off_task():
    assert should_hold_speech(DEDUP_BLOB) is True
    assert should_hold_speech("{") is True
    assert should_hold_speech("[") is True
    assert should_hold_speech(EMBODIMENT_DENIAL) is True
    assert should_hold_speech("Hello there.") is False
    assert should_hold_speech("Okay, I'll rest now.") is False


@pytest.mark.asyncio
async def test_off_task_json_is_not_spoken_retry_speaks(lp, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.set_scope("cloud")

    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "please rest"}]
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    streams = [
        _content_stream(DEDUP_BLOB),
        _content_stream("Okay, resting."),
    ]

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0))
            return _FakeTTS()

        async def post(self, *a, **k):
            raise AssertionError("cloud must not classify sleep")

    h._http_client = _Rec()
    await h._run_llm_and_tts("please rest")
    joined = " ".join(spoken)
    assert "is_duplicate" not in joined
    assert "Juniper" not in joined
    assert any("resting" in s.lower() for s in spoken), spoken
    hist = [m for m in h.conversation_history if m.get("role") == "assistant"]
    if hist:
        assert "is_duplicate" not in (hist[-1].get("content") or "")


@pytest.mark.asyncio
async def test_off_task_retry_exhausted_speaks_neutral(lp, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.set_scope("cloud")

    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "sleep now"}]
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    streams = [
        _content_stream(EMBODIMENT_DENIAL),
        _content_stream(DEDUP_BLOB),
    ]

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0))
            return _FakeTTS()

    h._http_client = _Rec()
    await h._run_llm_and_tts("sleep now")
    joined = " ".join(spoken)
    assert "is_duplicate" not in joined
    assert "physical robot body" not in joined
    assert any(NEUTRAL_LINE in s for s in spoken), spoken


@pytest.mark.asyncio
async def test_held_bracket_prose_is_spoken_at_end(lp, monkeypatch, tmp_path):
    """'[laughs] Sure thing.' is held as JSON-looking, then released."""
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.set_scope("cloud")

    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "are you ready"}]
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(_content_stream("[laughs] Sure thing."))
            return _FakeTTS()

    h._http_client = _Rec()
    await h._run_llm_and_tts("are you ready")
    joined = " ".join(spoken)
    assert "Sure thing" in joined, spoken
    assert joined.count("Sure thing") == 1


@pytest.mark.asyncio
async def test_empty_cleaned_reply_retries_then_neutral(lp, monkeypatch, tmp_path, caplog):
    """#182 may strip a JSON blob to empty; treat empty as off-task."""
    import logging
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.set_scope("cloud")

    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "please rest"}]
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    streams = [
        _content_stream(""),
        _content_stream(""),
    ]

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0) if streams else _content_stream(""))
            return _FakeTTS()

    h._http_client = _Rec()
    with caplog.at_level(logging.WARNING):
        await h._run_llm_and_tts("please rest")
    assert any(NEUTRAL_LINE in s for s in spoken), spoken
    assert "I'm here." in caplog.text
    assert any(r.levelno >= logging.WARNING for r in caplog.records
               if NEUTRAL_LINE in (r.getMessage() or ""))


@pytest.mark.asyncio
async def test_primary_stream_enqueues_ordinary_reply_live(lp, monkeypatch, tmp_path):
    """Ordinary first sentences must hit TTS during SSE, not after the turn."""
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.set_scope("cloud")

    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "hello there friend"}]
    flags: list[bool] = []
    spoken: list[str] = []
    orig = h._consume_chat_sse

    async def spy(*a, **k):
        flags.append(bool(k.get("enqueue", True)))
        return await orig(*a, **k)

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._consume_chat_sse = spy
    h._stream_tts_sentence = capture

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(_content_stream("Hello there. How are you?"))
            return _FakeTTS()

        async def post(self, *a, **k):
            raise AssertionError("cloud must not classify sleep")

    h._http_client = _Rec()
    await h._run_llm_and_tts("hello there friend")
    assert flags and flags[0] is True
    joined = " ".join(spoken)
    assert "Hello there" in joined
    assert joined.count("Hello there") == 1
