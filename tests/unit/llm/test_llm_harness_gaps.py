"""Gap coverage for llm_harness._llm_flow — the live-LLM leg (mocked here)
that the suite never drove: API-key gate, persona prefixing, the mocked
chat-completion round-trip incl. tool-call dispatch with the desires-queue
redirect/restore, the unknown-handler branch, and the malformed-arguments
fallback.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.llm import llm_harness as lh

pytestmark = pytest.mark.asyncio


@pytest.fixture
def instructions(tmp_path):
    f = tmp_path / "instructions.txt"
    f.write_text("BASE INSTRUCTIONS")
    return f


class _EchoTool:
    """Minimal Tool-shaped object; writes one desire line so the harness's
    'would enqueue' tail-read has something to show."""
    name = "echo_move"
    description = "test tool"
    parameters_schema = {"type": "object", "properties": {}}

    async def __call__(self, deps, **kwargs):
        qpath = os.environ["REACHY_DESIRES_PATH"]
        Path(qpath).write_text(json.dumps({
            "intent": "amused", "primitives": ["wiggle1"],
            "announce_text": None}) + "\n")
        return {"ok": True, "echo": kwargs}


def _fake_openai(monkeypatch, message):
    """Patch openai.AsyncOpenAI to return `message` from one create() call."""
    captured = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs
            create = self._create

            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=create))

        async def _create(self, **kwargs):
            captured["create_kwargs"] = kwargs
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    import openai
    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeClient)
    return captured


# ---- API-key gate -------------------------------------------------------------


async def test_llm_flow_without_api_key_returns_3(monkeypatch, instructions):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    rc = await lh._llm_flow(tools=[], prompt="hi", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 3


# ---- persona prefixing ----------------------------------------------------------


async def test_llm_flow_unknown_persona_warns_and_uses_base_prompt(
        monkeypatch, instructions, caplog):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)  # exit at key gate
    import logging
    with caplog.at_level(logging.WARNING, logger="llm-harness"):
        await lh._llm_flow(tools=[], prompt="hi", persona="NoSuchBot",
                           instructions_txt=instructions, dry_run=False)
    assert any("unknown persona" in r.message for r in caplog.records)


async def test_llm_flow_dry_run_with_real_persona_prefixes_attitude(
        instructions, capsys, monkeypatch):
    from reachy_subconscious_expression_app.identity.personas import PERSONAS
    p = PERSONAS[0]
    rc = await lh._llm_flow(tools=[], prompt="hi", persona=p.name,
                            instructions_txt=instructions, dry_run=True)
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    # Attitude precedes the base instructions in the assembled system prompt.
    assert out["system_prompt_first_300"].startswith(p.attitude[:50])


# ---- mocked live flow -------------------------------------------------------------


async def test_llm_flow_dispatches_tool_call_and_restores_queue_env(
        monkeypatch, instructions, capsys, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://litellm.test/v1")
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    sentinel_q = str(tmp_path / "outer-queue.jsonl")
    monkeypatch.setenv("REACHY_DESIRES_PATH", sentinel_q)

    msg = SimpleNamespace(
        content="Sure!",
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="echo_move", arguments='{"speed": 2}'))],
    )
    captured = _fake_openai(monkeypatch, msg)

    rc = await lh._llm_flow(tools=[_EchoTool()], prompt="dance",
                            persona=None, instructions_txt=instructions,
                            dry_run=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "LLM reply: Sure!" in out
    assert "TOOL CALL: echo_move({'speed': 2})" in out
    assert "→ result: {'ok': True, 'echo': {'speed': 2}}" in out
    # The tool ran against a TEMP queue and printed the would-enqueue line…
    assert "would enqueue: intent=amused primitives=['wiggle1']" in out
    # …and the operator's real queue env is restored afterwards.
    assert os.environ["REACHY_DESIRES_PATH"] == sentinel_q
    # Wiring: model + key + tool specs reached the client.
    assert captured["client_kwargs"] == {
        "api_key": "sk-test",
        "base_url": "https://litellm.test/v1",
    }
    assert captured["create_kwargs"]["model"] == "test-model"
    assert captured["create_kwargs"]["tools"][0]["function"]["name"] == "echo_move"


async def test_llm_flow_unknown_tool_call_prints_no_handler(
        monkeypatch, instructions, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://litellm.test/v1")
    msg = SimpleNamespace(
        content=None,
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="ghost_tool", arguments="{}"))],
    )
    _fake_openai(monkeypatch, msg)
    rc = await lh._llm_flow(tools=[_EchoTool()], prompt="x", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "no handler for ghost_tool" in out
    assert "(no text — only tool calls)" in out


async def test_llm_flow_malformed_tool_arguments_fall_back_to_empty(
        monkeypatch, instructions, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://litellm.test/v1")
    msg = SimpleNamespace(
        content="ok",
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="echo_move", arguments="NOT JSON {{{"))],
    )
    _fake_openai(monkeypatch, msg)
    rc = await lh._llm_flow(tools=[_EchoTool()], prompt="x", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 0
    out = capsys.readouterr().out
    # Dispatched with {} instead of crashing on the bad JSON.
    assert "TOOL CALL: echo_move({})" in out


async def test_llm_flow_base_url_env_reaches_client(monkeypatch, instructions):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://router.example/v1")
    msg = SimpleNamespace(content="hi", tool_calls=None)
    captured = _fake_openai(monkeypatch, msg)
    rc = await lh._llm_flow(tools=[], prompt="x", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 0
    assert captured["client_kwargs"]["base_url"] == "https://router.example/v1"


async def test_llm_flow_without_base_url_returns_3(monkeypatch, instructions):
    """LiteLLM key must not fall through to api.openai.com."""
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_API_BASE", raising=False)
    called = {"n": 0}

    class _Boom:
        def __init__(self, **kwargs):
            called["n"] += 1
            raise AssertionError(f"AsyncOpenAI must not be constructed: {kwargs}")

    import openai
    monkeypatch.setattr(openai, "AsyncOpenAI", _Boom)
    rc = await lh._llm_flow(tools=[], prompt="x", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 3
    assert called["n"] == 0


async def test_llm_flow_api_base_alias_reaches_client(monkeypatch, instructions):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_BASE", "https://lan-litellm.example/v1")
    msg = SimpleNamespace(content="hi", tool_calls=None)
    captured = _fake_openai(monkeypatch, msg)
    rc = await lh._llm_flow(tools=[], prompt="x", persona=None,
                            instructions_txt=instructions, dry_run=False)
    assert rc == 0
    assert captured["client_kwargs"]["base_url"] == "https://lan-litellm.example/v1"


# ---- invoke preview truncation ----------------------------------------------------


async def test_run_one_invoke_truncates_long_preview(monkeypatch, tmp_path, capsys):
    class _BigTool:
        name = "big"
        description = "returns a huge payload"
        parameters_schema = {"type": "object", "properties": {}}

        async def __call__(self, deps, **kw):
            return {"blob": "X" * 5000}

    monkeypatch.setattr(lh, "load_tool_instances", lambda p: [_BigTool()])
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "tools.txt").write_text("big\n")
    (profile / "instructions.txt").write_text("base")
    rc = await lh.run_one(None, invoke="big", invoke_args={},
                          profile_dir=profile)
    assert rc == 0
    out = capsys.readouterr().out
    preview = next(line for line in out.splitlines() if "→ result:" in line)
    assert "X" * 700 in preview
    assert preview.endswith("...")
    assert "X" * 4999 not in out
