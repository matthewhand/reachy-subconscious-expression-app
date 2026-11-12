"""LLM-classified sleep intent when the model skipped go_to_sleep.

TDD. Fake model only. No keyword matching on the user utterance.
LAN/device only; fail closed; skip when a tool already ran.
"""
from __future__ import annotations

import importlib
import inspect
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import sleep_intent
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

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
def lp(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    ps.reset_unavailable_notice()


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


class _FakePost:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        return self._payload


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


def _content_stream(text: str) -> list[str]:
    return [
        _sse({"choices": [{"delta": {"content": text}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]


def test_parse_sleep_verdict_is_structured_json():
    assert sleep_intent.parse_sleep_verdict('{"sleep": true}') is True
    assert sleep_intent.parse_sleep_verdict('{"sleep": false}') is False
    assert sleep_intent.parse_sleep_verdict("not json") is None
    assert sleep_intent.parse_sleep_verdict("") is None


def test_classifier_source_has_no_utterance_keyword_list():
    src = inspect.getsource(sleep_intent)
    assert "nap time" not in src
    assert "goodnight" not in src
    assert "_SLEEP_PHRASES" not in src
    assert "_KEYWORDS" not in src
    assert "user_text.lower()" not in src
    assert "in user_text" not in src


@pytest.mark.asyncio
async def test_classify_uses_fake_model_not_user_text(monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    seen: list[str] = []

    async def complete(prompt: str) -> str:
        seen.append(prompt)
        # Utterance has no sleep words; model still says yes.
        return '{"sleep": true}'

    out = await sleep_intent.classify_sleep_utterance(
        "that's enough for tonight",
        complete=complete,
        scope="lan",
        destination="lan",
    )
    assert out is True
    assert seen and "that's enough for tonight" in seen[0]

    async def no_sleep(prompt: str) -> str:
        return '{"sleep": false}'

    out = await sleep_intent.classify_sleep_utterance(
        "please go to sleep now",
        complete=complete if False else no_sleep,
        scope="lan",
        destination="lan",
    )
    assert out is False


@pytest.mark.asyncio
async def test_classify_fail_closed_on_error_and_cloud(monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    async def boom(prompt: str) -> str:
        raise RuntimeError("model down")

    assert await sleep_intent.classify_sleep_utterance(
        "rest", complete=boom, scope="lan", destination="lan",
    ) is None
    async def yes(prompt: str) -> str:
        return '{"sleep": true}'

    assert await sleep_intent.classify_sleep_utterance(
        "rest", complete=yes, scope="cloud", destination="cloud",
    ) is None
    assert sleep_intent.may_classify(scope="cloud", destination="lan") is False
    assert sleep_intent.may_classify(scope="lan", destination="cloud") is False
    assert sleep_intent.may_classify(scope="lan", destination="lan") is True
    assert sleep_intent.may_classify(scope="device", destination="device") is True


def test_classifier_default_off_even_on_lan(monkeypatch):
    monkeypatch.delenv("REACHY_SLEEP_INTENT_CLASSIFIER", raising=False)
    assert sleep_intent.classifier_enabled() is False
    assert sleep_intent.may_classify(scope="lan", destination="lan") is False


def test_classifier_on_only_for_lan_device(monkeypatch):
    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    assert sleep_intent.classifier_enabled() is True
    assert sleep_intent.may_classify(scope="lan", destination="lan") is True
    assert sleep_intent.may_classify(scope="device", destination="device") is True
    assert sleep_intent.may_classify(scope="cloud", destination="lan") is False


@pytest.mark.asyncio
async def test_no_tool_lan_sleep_intent_writes_guardian_verb(lp, monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://llm.test/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "that's enough for tonight"}]
    spoken: list[str] = []

    async def capture(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = capture
    streams = [_content_stream("Sure thing.")]
    posts: list[dict] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(streams.pop(0))
            return _FakeTTS()

        async def post(self, url, **kwargs):
            posts.append(kwargs.get("json") or {})
            return _FakePost({
                "choices": [{"message": {"content": '{"sleep": true}'}}],
            })

    h._http_client = _Rec()
    await h._run_llm_and_tts("that's enough for tonight")
    assert posts, "expected a structured classify POST"
    classify_body = posts[0]
    assert classify_body.get("stream") in (None, False)
    content = json.dumps(classify_body)
    assert "that's enough for tonight" in content
    got = live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file())
    assert got and got[0][0] == live_contracts.VERB_SLEEP


@pytest.mark.asyncio
async def test_sleep_classifier_default_off_makes_no_post(lp, monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_SLEEP_INTENT_CLASSIFIER", raising=False)
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://llm.test/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "that's enough"}]
    posts: list = []

    async def capture(sentence, gen=None):
        return None

    h._stream_tts_sentence = capture

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(_content_stream("Alright."))
            return _FakeTTS()

        async def post(self, *a, **k):
            posts.append("classify")
            raise AssertionError("classifier must default OFF")

    h._http_client = _Rec()
    await h._run_llm_and_tts("that's enough")
    assert posts == []
    got = live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file())
    assert got == []


@pytest.mark.asyncio
async def test_sleep_intent_skipped_when_tool_called(lp, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.conscious.conv_mode_tool import (
        SetModeTool,
    )
    from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt

    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://llm.test/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {**getattr(core, "ALL_TOOLS", {}), tool.name: tool}
    core.ALL_TOOL_SPECS = (
        [s for s in getattr(core, "ALL_TOOL_SPECS", []) if s.get("name") != "set_mode"]
        + [tool.spec()]
    )
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        posts: list = []
        first = [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_sleep", "type": "function",
                "function": {"name": "set_mode",
                             "arguments": '{"mode":"sleep"}'},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ]
        follow = _content_stream("Okay, sleeping.")

        class _Rec:
            is_closed = False

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    body = kwargs.get("json") or {}
                    if body.get("tool_choice") == "none":
                        return _FakeLLM(follow)
                    return _FakeLLM(first)
                return _FakeTTS()

            async def post(self, *a, **k):
                posts.append("classify")
                raise AssertionError("must not classify when a tool ran")

        async def capture(sentence, gen=None):
            return None

        h._stream_tts_sentence = capture
        h._http_client = _Rec()
        await h._run_llm_and_tts("please rest")
        assert posts == []
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


@pytest.mark.asyncio
async def test_sleep_intent_fail_closed_on_bad_model(lp, monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_SLEEP_INTENT_CLASSIFIER", "1")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://llm.test/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "that's enough"}]

    async def capture(sentence, gen=None):
        return None

    h._stream_tts_sentence = capture

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(_content_stream("Alright."))
            return _FakeTTS()

        async def post(self, *a, **k):
            raise RuntimeError("proxy down")

    h._http_client = _Rec()
    await h._run_llm_and_tts("that's enough")
    got = live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file())
    assert got == []


@pytest.mark.asyncio
async def test_cloud_scope_never_classifies_sleep(lp, monkeypatch, tmp_path):
    ps.set_scope("cloud")
    h = _handler(lp)
    h.conversation_history = [{"role": "user", "content": "that's enough"}]
    posts: list = []

    async def capture(sentence, gen=None):
        return None

    h._stream_tts_sentence = capture

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" in str(url):
                return _FakeLLM(_content_stream("Alright."))
            return _FakeTTS()

        async def post(self, *a, **k):
            posts.append("classify")
            return _FakePost({
                "choices": [{"message": {"content": '{"sleep": true}'}}],
            })

    h._http_client = _Rec()
    await h._run_llm_and_tts("that's enough")
    assert posts == []
    got = live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file())
    assert got == []
