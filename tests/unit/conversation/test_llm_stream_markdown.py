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

from reachy_subconscious_expression_app.tts import speech_text as st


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
    assert "normalize_tts_text" in tts


def _sse_tool(name: str = "remember") -> str:
    return "data: " + json.dumps({
        "choices": [{
            "delta": {
                "tool_calls": [{
                    "index": 0,
                    "id": "call_1",
                    "function": {"name": name, "arguments": "{}"},
                }],
            },
        }],
    })


@pytest.mark.asyncio
async def test_consume_preserves_token_edge_spaces_byte_identical(lp):
    """Blocking: per-token sanitize must not eat the leading space on ' there'."""
    chunks = ["Hello", " there", " how", " are", " you?", " I", " am", " fine."]
    h = _handler(lp)
    tokens, sentences = await _consume(lp, h, [_sse(c) for c in chunks])
    joined = "".join(tokens)
    expected = st.sanitize_speech_text("".join(chunks)).text
    assert joined == expected
    assert joined == "Hello there how are you? I am fine."
    assert "Hellothere" not in joined
    blob = "".join(sentences)
    assert "Hellothere" not in blob
    assert "Hello" in blob and "fine" in blob


@pytest.mark.asyncio
async def test_consume_inline_italic_does_not_glue_words(lp):
    chunks = ["I", " *really*", " like", " it."]
    h = _handler(lp)
    tokens, _ = await _consume(lp, h, [_sse(c) for c in chunks])
    joined = "".join(tokens)
    assert joined == st.sanitize_speech_text("".join(chunks)).text
    assert joined == "I really like it."


@pytest.mark.asyncio
async def test_consume_split_stage_direction_dropped(lp):
    chunks = ["Sure", "!", " *", "adjusts", " sunglasses", "*", " Let", "'s", " go."]
    h = _handler(lp)
    tokens, _ = await _consume(lp, h, [_sse(c) for c in chunks])
    joined = "".join(tokens)
    assert joined == "Sure! Let's go."
    assert "adjusts" not in joined.lower()


@pytest.mark.asyncio
async def test_consume_split_backticks(lp):
    chunks = ["Use", " `", "ls", "`", " now."]
    h = _handler(lp)
    tokens, _ = await _consume(lp, h, [_sse(c) for c in chunks])
    assert "".join(tokens) == "Use ls now."


@pytest.mark.asyncio
async def test_consume_star_bold_splits_match_whole(lp):
    chunks = ["*", "*bold", "**"]
    h = _handler(lp)
    tokens, _ = await _consume(lp, h, [_sse(c) for c in chunks])
    joined = "".join(tokens)
    assert joined == st.sanitize_speech_text("".join(chunks)).text
    assert joined == "bold"


@pytest.mark.asyncio
async def test_followup_stream_keeps_sanitizer_carry(lp):
    """Tool-call follow-up must reuse the turn sanitizer so a fence stay closed."""
    h = _handler(lp)
    chunker = lp.SentenceChunker()
    queue: asyncio.Queue = asyncio.Queue()
    tokens: list[str] = []
    first = _FakeSSE([
        _sse("Intro.\n```py\n"),
        _sse_tool("remember"),
        "data: [DONE]",
    ])
    tools = await h._consume_chat_sse(
        first, chunker, queue, tokens, lambda: None, apply_tools=True,
    )
    assert tools and tools[0]["name"] == "remember"
    second = _FakeSSE([
        _sse("print('secret')\n```\nOutro."),
        "data: [DONE]",
    ])
    await h._consume_chat_sse(
        second, lp.SentenceChunker(), queue, tokens, lambda: None,
        apply_tools=False,
    )
    joined = "".join(tokens)
    assert "print" not in joined
    assert "secret" not in joined
    assert "Intro" in joined
    assert "Outro" in joined


def test_tts_worker_owns_sanitizer_and_does_not_reset_shared(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._tts_worker)
    assert "_reset_speech_sanitizer" not in src
    assert "SpeechTextSanitizer" in src
    run = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts)
    assert "_llm_stream_sanitizer" in run or "SpeechTextSanitizer" in run
