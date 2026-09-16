"""Chat-completions tool loop over the shared catalog."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from reachy_subconscious_expression_app.conversation import chat_tools, tool_catalog


class EchoTool:
    name = "echo"
    description = "Echo."
    parameters_schema = {"type": "object", "properties": {"text": {"type": "string"}}}

    def spec(self):
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps, **kwargs):
        return {"echo": kwargs.get("text")}


class FakeCompletions:
    def __init__(self, rounds):
        self.rounds = list(rounds)
        self.calls = []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.rounds.pop(0)


@pytest.fixture(autouse=True)
def _reset_catalog():
    tool_catalog.reset()
    yield
    tool_catalog.reset()


def _msg(content=None, tool_calls=None):
    return SimpleNamespace(
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content=content, tool_calls=tool_calls, id="m1")
            )
        ]
    )


@pytest.mark.asyncio
async def test_run_tool_turn_dispatches_then_answers():
    tool_catalog.register(EchoTool())
    tc = SimpleNamespace(
        id="call-1",
        function=SimpleNamespace(name="echo", arguments=json.dumps({"text": "hi"})),
    )
    client = SimpleNamespace(
        chat=SimpleNamespace(
            completions=FakeCompletions([
                _msg(tool_calls=[tc]),
                _msg(content="It echoed."),
            ])
        )
    )
    messages = [{"role": "user", "content": "ping"}]
    final = await chat_tools.run_tool_turn(
        client, model="qwen", messages=messages, deps=None,
    )
    assert final["content"] == "It echoed."
    assert any(m.get("role") == "tool" for m in messages)
    assert client.chat.completions.calls[0]["tools"]
    assert client.chat.completions.calls[0]["tool_choice"] == "auto"
    tool_msg = next(m for m in messages if m.get("role") == "tool")
    assert json.loads(tool_msg["content"]) == {"echo": "hi"}
