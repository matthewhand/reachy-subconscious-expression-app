"""INFO logs for every tool dispatch and per-turn finish_reason / tool_calls."""
from __future__ import annotations

import importlib
import json
import logging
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
    )


class _SecretTool:
    name = "go_to_sleep"

    def spec(self):
        return {
            "type": "function", "name": self.name,
            "description": "sleep",
            "parameters": {"type": "object", "properties": {}},
        }

    def __call__(self, deps=None, **kw):
        return {"status": "sleeping"}


@pytest.mark.asyncio
async def test_tool_dispatch_logged_name_and_redacted_args(lp, caplog):
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = _SecretTool()
    core.ALL_TOOLS = {tool.name: tool}
    core.ALL_TOOL_SPECS = [tool.spec()]
    try:
        h = _handler(lp)
        with caplog.at_level(logging.INFO, logger=lp.logger.name):
            await h._apply_tool_calls([{
                "id": "call_1",
                "name": "go_to_sleep",
                "arguments": json.dumps({
                    "reason": "user asked",
                    "api_key": "sk-secret-value",
                    "token": "tok-live",
                }),
            }])
        text = caplog.text
        assert "go_to_sleep" in text
        assert "dispatch" in text.lower()
        assert "sk-secret-value" not in text
        assert "tok-live" not in text
        assert "user asked" in text
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved


class _FakeLLM:
    status_code = 200

    def __init__(self, lines):
        self._lines = list(lines)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        for line in self._lines:
            yield line


def _sse(obj) -> str:
    return "data: " + json.dumps(obj)


@pytest.mark.asyncio
async def test_stream_logs_finish_reason_and_tool_call_presence(lp, caplog):
    h = _handler(lp)
    lines = [
        _sse({"choices": [{"delta": {"content": "Hi."}}]}),
        _sse({"choices": [{"delta": {}, "finish_reason": "stop"}]}),
        "data: [DONE]",
    ]
    q: list[str] = []

    class _Q:
        async def put(self, item):
            q.append(item)

    with caplog.at_level(logging.INFO, logger=lp.logger.name):
        calls = await h._consume_chat_sse(
            _FakeLLM(lines),
            lp.SentenceChunker(),
            _Q(),
            [],
            lambda: None,
            apply_tools=True,
        )
    assert calls == []
    text = caplog.text
    assert "finish_reason=stop" in text
    assert "tool_calls=0" in text or "tool_calls=no" in text
