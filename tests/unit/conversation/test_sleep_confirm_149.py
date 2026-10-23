"""Issue #149 — sleep confirmation waits for playback; chunker/TTS cleanup.

TDD: flush Sleep only after queued PCM would have finished; barge-in still
discards the deferred verb; streamed decimals and common abbreviations stay
in one chunk; odd whitespace is normalised before TTS.
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
from reachy_subconscious_expression_app.core import live_contracts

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


class _FakeLLM:
    def __init__(self, lines):
        self.status_code = 200
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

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


def _install_set_mode(monkeypatch):
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    return core, saved


def _sleep_turn_streams():
    return [
        [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_sleep", "type": "function",
                "function": {"name": "set_mode",
                             "arguments": '{"mode":"sleep"}'},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ],
        [
            _sse({"choices": [{"delta": {"content": "Okay, sleeping."}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
            "data: [DONE]",
        ],
    ]


def _wire_llm(h, streams):
    class _Client:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0))
            return _FakeTTS()

    h._http_client = _Client()


@pytest.mark.asyncio
async def test_sleep_flush_waits_for_playback_not_just_synth(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    core, saved = _install_set_mode(monkeypatch)
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        order: list[str] = []
        slept: list[float] = []

        async def capture(sentence, gen=None):
            order.append("synth")
            h._note_tts_queued(int(0.4 * 16000), 16000)

        h._stream_tts_sentence = capture
        _wire_llm(h, _sleep_turn_streams())

        real_sleep = asyncio.sleep

        async def spy_sleep(delay, *a, **k):
            slept.append(float(delay))
            await real_sleep(0)

        monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
        await h._run_llm_and_tts("please rest")
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert "synth" in order
        assert any(0.55 <= s <= 10.0 for s in slept), slept
        assert got and got[0][0] == live_contracts.VERB_SLEEP
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_barge_in_during_playback_wait_discards_sleep(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    if sleep_lock.is_locked():
        sleep_lock.unlock(reason="test")
    if estop_latch.is_latched():
        estop_latch.clear(reason="test")

    core, saved = _install_set_mode(monkeypatch)
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        synth_done = asyncio.Event()

        async def capture(sentence, gen=None):
            h._note_tts_queued(int(8 * 16000), 16000)
            synth_done.set()

        h._stream_tts_sentence = capture
        _wire_llm(h, _sleep_turn_streams())
        task = asyncio.create_task(h._run_llm_and_tts("please rest"))
        await asyncio.wait_for(synth_done.wait(), timeout=1)
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


def test_chunker_holds_decimal_point_across_streamed_tokens(lp):
    chunker = lp.SentenceChunker(min_chunk_len=2)
    chunks: list[str] = []
    for tok in ("The gap is 1", ".", "3 light-seconds", "."):
        chunks.extend(chunker.feed(tok))
    leftover = chunker.flush()
    if leftover:
        chunks.append(leftover)
    joined = " ".join(chunks)
    assert not any(c.rstrip().endswith("1.") for c in chunks)
    assert "1.3 light-seconds" in joined.replace("  ", " ")


def test_chunker_holds_common_abbreviations(lp):
    chunker = lp.SentenceChunker(min_chunk_len=2)
    chunks: list[str] = []
    for tok in ("Dr", ".", " Smith is here", "."):
        chunks.extend(chunker.feed(tok))
    leftover = chunker.flush()
    if leftover:
        chunks.append(leftover)
    assert chunks == ["Dr. Smith is here."]


def test_chunker_integer_sentence_still_flushes(lp):
    """A finished '3.' is held only until flush / the next token — not stuck."""
    chunker = lp.SentenceChunker(min_chunk_len=2)
    assert chunker.feed("The answer is 3.") == []
    assert chunker.flush() == "The answer is 3."
    chunker = lp.SentenceChunker(min_chunk_len=2)
    chunks: list[str] = []
    chunks.extend(chunker.feed("The answer is 3."))
    chunks.extend(chunker.feed(" Next."))
    leftover = chunker.flush()
    if leftover:
        chunks.append(leftover)
    assert chunks == ["The answer is 3.", "Next."]


def test_normalize_tts_text_collapses_unicode_space(lp):
    raw = "Going\u00a0to\u202fsle\u200bep now."
    cleaned = lp.normalize_tts_text(raw)
    assert cleaned == "Going to sleep now."
    assert "\u00a0" not in cleaned
    assert "\u202f" not in cleaned
    assert "\u200b" not in cleaned


def test_stream_tts_normalises_before_payload(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._stream_tts_sentence)
    assert "normalize_tts_text" in src


def test_no_phrase_matching_in_playback_wait(lp):
    src = inspect.getsource(lp.LocalPipelineHandler._run_llm_and_tts).lower()
    for phrase in ("go to sleep", "nap time", "goodnight"):
        assert phrase not in src


def test_primary_stt_timeout_default_is_nine_seconds():
    from reachy_subconscious_expression_app.conversation import remote_stt
    assert remote_stt.DEFAULT_PRIMARY_TIMEOUT_S == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_reply_playback_flag_set_on_queue_and_cleared_after_wait(lp):
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    h = _handler(lp)
    h._now = lambda: 100.0
    h._tts_play_until = 0.0
    h._note_tts_queued(16000, 16000)
    assert barge_signal.reply_playback_active() is True
    h._now = lambda: 200.0
    await h._wait_for_queued_playback()
    assert barge_signal.reply_playback_active() is False
    barge_signal.reset_for_tests()


@pytest.mark.asyncio
async def test_barge_in_while_tts_still_synthesising_releases_reply_latch(lp):
    """LLM done, turn awaiting tts_task, user barges in: latch must clear."""
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "hi"}]
    started = asyncio.Event()

    async def capture(sentence, gen=None):
        h._note_tts_queued(int(3 * 16000), 16000)
        started.set()
        await asyncio.Event().wait()  # synth still running

    h._stream_tts_sentence = capture
    _wire_llm(h, [[
        _sse({"choices": [{"delta": {"content": "Hello there. How are you?"}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]])
    h._current_turn_task = task = asyncio.create_task(h._run_llm_and_tts("hi"))
    await asyncio.wait_for(started.wait(), timeout=1)
    await asyncio.sleep(0.05)
    h._interrupt_active_turn("test")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert barge_signal.reply_playback_active() is False
    barge_signal.reset_for_tests()


def test_reply_latch_self_expires():
    import time
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    barge_signal.set_reply_playback(True)
    assert barge_signal.reply_playback_active() is True
    assert barge_signal.reply_playback_active(time.monotonic() + 61) is False
    barge_signal.reset_for_tests()


@pytest.mark.asyncio
async def test_barge_in_during_playback_wait_releases_reply_latch(lp):
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "hi"}]
    entered = asyncio.Event()

    async def capture(sentence, gen=None):
        h._note_tts_queued(int(30 * 16000), 16000)

    real_wait = h._wait_for_queued_playback

    async def hang_wait():
        entered.set()
        await real_wait()

    h._stream_tts_sentence = capture
    h._wait_for_queued_playback = hang_wait
    _wire_llm(h, [[
        _sse({"choices": [{"delta": {"content": "Hello there."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]])
    h._current_turn_task = task = asyncio.create_task(h._run_llm_and_tts("hi"))
    await asyncio.wait_for(entered.wait(), timeout=1)
    await asyncio.sleep(0.05)
    h._interrupt_active_turn("test")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert barge_signal.reply_playback_active() is False
    barge_signal.reset_for_tests()


@pytest.mark.asyncio
async def test_tts_error_releases_reply_latch(lp):
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "hi"}]

    async def boom(sentence, gen=None):
        h._note_tts_queued(int(2 * 16000), 16000)
        raise RuntimeError("tts down")

    h._stream_tts_sentence = boom
    _wire_llm(h, [[
        _sse({"choices": [{"delta": {"content": "Hello there."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]])
    await h._run_llm_and_tts("hi")
    assert barge_signal.reply_playback_active() is False
    barge_signal.reset_for_tests()


@pytest.mark.asyncio
async def test_llm_exception_after_queued_audio_releases_reply_latch(lp):
    from reachy_subconscious_expression_app.core import barge_signal

    barge_signal.reset_for_tests()
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "hi"}]

    async def consume(response, chunker, sentence_queue, assistant_tokens, *a, **k):
        assistant_tokens.append("Hello there.")
        await sentence_queue.put("Hello there.")
        raise RuntimeError("llm down")

    async def capture(sentence, gen=None):
        h._note_tts_queued(int(2 * 16000), 16000)

    h._consume_chat_sse = consume
    h._stream_tts_sentence = capture
    _wire_llm(h, [[
        _sse({"choices": [{"delta": {"content": "Hello there."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]])
    with pytest.raises(RuntimeError, match="llm down"):
        await h._run_llm_and_tts("hi")
    assert barge_signal.reply_playback_active() is False
    barge_signal.reset_for_tests()
