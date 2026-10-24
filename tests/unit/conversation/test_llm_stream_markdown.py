"""Layer 1: strip markdown from the LLM token stream before history / UI / chunker.

TTS still sanitizes at the speak choke (layer 2). Emphasis split across
SSE deltas (``*`` then ``*bold**``) must not leak markers into history.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
import types

import pytest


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


def _sse(text: str) -> str:
    return "data: " + json.dumps({"choices": [{"delta": {"content": text}}]})


class _FakeSSE:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = list(lines)
        self.closed = False

    async def aclose(self):
        self.closed = True

    async def aiter_lines(self):
        for line in self._lines:
            yield line


async def _consume(lp, h, lines):
    chunker = lp.SentenceChunker()
    queue: asyncio.Queue = asyncio.Queue()
    tokens: list[str] = []
    resp = _FakeSSE(list(lines) + ["data: [DONE]"])
    await h._consume_chat_sse(
        resp, chunker, queue, tokens, lambda: None, apply_tools=False,
    )
    sentences: list[str] = []
    while not queue.empty():
        sentences.append(queue.get_nowait())
    return tokens, sentences


@pytest.mark.asyncio
async def test_stream_strips_bold_before_history_and_chunker(lp):
    h = _handler(lp)
    tokens, sentences = await _consume(lp, h, [
        _sse("Hello **"),
        _sse("world**."),
    ])
    joined = "".join(tokens)
    assert "*" not in joined
    assert "Hello" in joined and "world" in joined
    blob = " ".join(sentences)
    assert "*" not in blob
    assert "world" in blob


@pytest.mark.asyncio
async def test_star_then_star_bold_does_not_reach_history(lp):
    h = _handler(lp)
    tokens, sentences = await _consume(lp, h, [
        _sse("*"),
        _sse("*bold**"),
    ])
    joined = "".join(tokens)
    assert joined == "bold"
    assert "*" not in joined
    assert "*" not in " ".join(sentences)


@pytest.mark.asyncio
async def test_tool_json_never_enters_reply_tokens(lp):
    """Root leak: memory-tool JSON in delta.content must not become the reply."""
    h = _handler(lp)
    blob = (
        '{"is_duplicate": false, "uuid": null, '
        '"summary": "user asked about the weather"}'
    )
    tokens, sentences = await _consume(lp, h, [_sse(blob)])
    joined = "".join(tokens) + " ".join(sentences)
    assert "is_duplicate" not in joined
    assert "uuid" not in joined
    assert "summary" not in joined
    assert "{" not in joined


@pytest.mark.asyncio
async def test_json_then_prose_keeps_only_prose(lp):
    h = _handler(lp)
    tokens, sentences = await _consume(lp, h, [
        _sse('{"is_duplicate": false, "uuid": null} '),
        _sse("I remember that."),
    ])
    joined = "".join(tokens)
    assert "is_duplicate" not in joined
    assert "I remember that." in joined


def test_apply_tool_calls_does_not_enqueue_results(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._apply_tool_calls)
    assert "sentence_queue" not in src
    assert '"role": "tool"' in src or "'role': 'tool'" in src


@pytest.mark.asyncio
async def test_stream_layer_does_not_replace_tts_layer(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._consume_chat_sse)
    assert "stream_san" in src
    tts = inspect.getsource(lp.LocalPipelineHandler._stream_tts_sentence)
    assert "_prepare_speech_chunk" in tts
    assert "normalize_tts_text" in tts
