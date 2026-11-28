"""Issue #269: Pipecat voice sessions carry Reachy's persona + tools and run
server tool calls through the local registry dispatch."""

from __future__ import annotations

import asyncio
import json

import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import pipecat_tools as ptools


def _tool(name):
    return {"type": "function", "function": {
        "name": name, "description": "d",
        "parameters": {"type": "object", "properties": {}}}}


class _Host:
    def __init__(self, *, result='{"ok": true, "mode": "sleep"}', boom=False):
        self.calls = []
        self._result = result
        self._boom = boom

    def instructions(self):
        return "You are Reachy, a small robot."

    def tools(self):
        return [_tool("get_mode"), _tool("set_mode")]

    async def dispatch(self, name, arguments):
        self.calls.append((name, arguments))
        if self._boom:
            raise RuntimeError("tool exploded")
        return self._result


class _Channel:
    def __init__(self):
        self.readyState = "open"
        self.sent = []
        self._handlers = {}

    def on(self, name):
        def deco(fn):
            self._handlers[name] = fn
            return fn
        return deco

    def send(self, message):
        self.sent.append(message)

    def fire(self, name, *args):
        return self._handlers[name](*args)


def _call_msg(name="get_mode", call_id="call-1", args=None):
    return json.dumps({"label": "rtvi-ai", "type": "llm-function-call", "data": {
        "function_name": name, "tool_call_id": call_id, "args": args or {}}})


@pytest.fixture(autouse=True)
def _reset():
    pc.reset_for_tests()
    pc.set_tool_host(None)
    yield
    pc.set_tool_host(None)
    pc.reset_for_tests()


# ---- session body -----------------------------------------------------------

def test_session_options_unchanged_without_extras():
    assert pc.session_options(voice_mode="pipecat", persona="reachy") == {
        "voice_mode": "pipecat", "persona": "reachy"}


def test_session_options_carry_instructions_and_tools():
    body = pc.session_options(voice_mode="pipecat", persona="reachy",
                              instructions="You are Reachy.", tools=[_tool("get_mode")])
    assert body["instructions"] == "You are Reachy."
    assert [t["function"]["name"] for t in body["tools"]] == ["get_mode"]


def test_session_options_cap_instruction_bytes():
    body = pc.session_options(voice_mode="pipecat",
                              instructions="é" * ptools.MAX_INSTRUCTION_BYTES)
    assert len(body["instructions"].encode()) <= ptools.MAX_INSTRUCTION_BYTES


def test_client_session_body_uses_tool_host():
    pc.set_tool_host(_Host())
    body = pc.get_client()._session_body(persona="reachy")
    assert body["voice_mode"]
    assert body["persona"] == "reachy"
    assert body["instructions"] == "You are Reachy, a small robot."
    assert [t["function"]["name"] for t in body["tools"]] == ["get_mode", "set_mode"]


def test_client_session_body_survives_broken_host():
    class _Broken(_Host):
        def tools(self):
            raise RuntimeError("no registry")

        def instructions(self):
            raise RuntimeError("no prompt")

    pc.set_tool_host(_Broken())
    body = pc.get_client()._session_body(persona="")
    assert "tools" not in body and "instructions" not in body


# ---- RTVI function-call parsing --------------------------------------------

def test_parse_function_call_accepts_rtvi_call_text_and_bytes():
    call = ptools.parse_function_call(_call_msg(args={"x": 1}))
    assert call == {"function_name": "get_mode", "tool_call_id": "call-1", "args": {"x": 1}}
    assert ptools.parse_function_call(_call_msg().encode()) == {
        "function_name": "get_mode", "tool_call_id": "call-1", "args": {}}


@pytest.mark.parametrize("raw", [
    None, 5, "not json", json.dumps([1]),
    json.dumps({"label": "rtvi-ai", "type": "bot-llm-text", "data": {"text": "hi"}}),
    json.dumps({"label": "other", "type": "llm-function-call", "data": {
        "function_name": "x", "tool_call_id": "1", "args": {}}}),
    json.dumps({"label": "rtvi-ai", "type": "llm-function-call", "data": {"function_name": "x"}}),
])
def test_parse_function_call_ignores_everything_else(raw):
    assert ptools.parse_function_call(raw) is None


def test_result_message_shape_parses_json_objects():
    call = {"function_name": "get_mode", "tool_call_id": "c9", "args": {"a": 1}}
    msg = ptools.function_call_result(call, '{"ok": true, "mode": "sleep"}')
    assert msg["label"] == "rtvi-ai"
    assert msg["type"] == "llm-function-call-result"
    assert isinstance(msg["id"], str) and msg["id"]
    assert msg["data"] == {"function_name": "get_mode", "tool_call_id": "c9",
                           "arguments": {"a": 1}, "result": {"ok": True, "mode": "sleep"}}


def test_result_message_keeps_plain_text_and_caps_size():
    call = {"function_name": "camera", "tool_call_id": "c1", "args": {}}
    assert ptools.function_call_result(call, "plain")["data"]["result"] == "plain"
    big = ptools.function_call_result(call, json.dumps({"blob": "x" * 50000}))
    assert len(json.dumps(big["data"]["result"])) <= ptools.MAX_RESULT_BYTES + 100
    assert big["data"]["result"]["truncated"] is True


# ---- data channel round trip ------------------------------------------------

async def _settle():
    for _ in range(20):
        await asyncio.sleep(0)


async def test_function_call_on_data_channel_dispatches_and_replies():
    host = _Host()
    pc.set_tool_host(host)
    client = pc.get_client()
    channel = _Channel()
    client._dc = channel
    pc._bind_data_channel_events(channel, on_message=client._on_dc_message)
    channel.fire("message", _call_msg(args={"verbose": True}))
    await _settle()
    assert host.calls == [("get_mode", json.dumps({"verbose": True}))]
    reply = json.loads(channel.sent[-1])
    assert reply["type"] == "llm-function-call-result"
    assert reply["data"]["tool_call_id"] == "call-1"
    assert reply["data"]["result"] == {"ok": True, "mode": "sleep"}


async def test_function_call_without_host_replies_error_not_silence():
    client = pc.get_client()
    channel = _Channel()
    client._dc = channel
    pc._bind_data_channel_events(channel, on_message=client._on_dc_message)
    channel.fire("message", _call_msg())
    await _settle()
    reply = json.loads(channel.sent[-1])
    assert reply["data"]["result"]["ok"] is False


async def test_tool_exception_becomes_error_result():
    pc.set_tool_host(_Host(boom=True))
    client = pc.get_client()
    channel = _Channel()
    client._dc = channel
    pc._bind_data_channel_events(channel, on_message=client._on_dc_message)
    channel.fire("message", _call_msg())
    await _settle()
    reply = json.loads(channel.sent[-1])
    assert reply["data"]["result"] == {"ok": False, "error": "RuntimeError"}


async def test_text_messages_still_reach_health_ring(monkeypatch):
    seen = []
    from reachy_subconscious_expression_app.core import obs_status
    monkeypatch.setattr(obs_status, "note_reply_text", lambda text, kind: seen.append(text))
    client = pc.get_client()
    channel = _Channel()
    pc._bind_data_channel_events(channel, on_message=client._on_dc_message)
    channel.fire("message", json.dumps({"label": "rtvi-ai", "type": "bot-llm-text",
                                        "data": {"text": "hello"}}))
    await _settle()
    assert seen == ["hello"]
    assert channel.sent == []


def test_attach_data_channel_accepts_on_message():
    class _Peer:
        def __init__(self):
            self.channel = _Channel()

        def createDataChannel(self, label, ordered=True):
            return self.channel

    got = []
    peer = _Peer()
    ch = pc.attach_data_channel(peer, on_message=got.append)
    ch.fire("message", "x")
    assert got == ["x"]


# ---- the local pipeline host -------------------------------------------------

async def test_local_host_uses_registry_dispatch_and_instructions(monkeypatch):
    class _Handler:
        def __init__(self):
            self.dispatched = []

        def _get_instructions(self):
            return "You are Reachy.\n\n## SPEAKER TAGS\nUse [S1] tags."

        async def _dispatch_registry_tool(self, name, arguments):
            self.dispatched.append((name, arguments))
            return '{"ok": true}'

    import sys
    import types
    from reachy_subconscious_expression_app import conversation as conv_pkg
    fake = types.SimpleNamespace(installed_chat_tools=lambda speaker_notes=True: [_tool("get_mode")])
    monkeypatch.setitem(sys.modules,
                        "reachy_subconscious_expression_app.conversation.local_pipeline", fake)
    monkeypatch.setattr(conv_pkg, "local_pipeline", fake, raising=False)
    handler = _Handler()
    host = ptools.LocalPipelineToolHost(handler)
    assert host.instructions() == "You are Reachy."
    assert [t["function"]["name"] for t in host.tools()] == ["get_mode"]
    assert await host.dispatch("get_mode", "{}") == '{"ok": true}'
    assert handler.dispatched == [("get_mode", "{}")]


def test_prime_voice_mode_installs_tool_host_before_start():
    from pathlib import Path
    from reachy_subconscious_expression_app.conversation import __file__ as conv_init
    text = (Path(conv_init).parent / "local_pipeline.py").read_text()
    start = text.index("async def _prime_voice_mode")
    src = text[start:text.index("async def _process_turn", start)]
    assert src.index("set_tool_host(") < src.index("start_for_conversation()")
