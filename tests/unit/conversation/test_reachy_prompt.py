"""Reachy persona prompt must replace Pollen's generic vendor script.

TDD: get_session_instructions() and the local-pipeline system prompt
carry embodiment + go_to_sleep in every processing scope.
"""
from __future__ import annotations

import importlib
import sys
import types

import pytest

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
    root.__path__ = []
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
    prompts = types.ModuleType("reachy_mini_conversation_app.prompts")
    prompts.get_session_instructions = lambda: (
        "## TOOL & MOVEMENT RULES\n"
        "The head can move (left/right/up/down/front).\n"
        "Enable head tracking when looking at a person.\n"
        "You are a helpful assistant.\n"
    )
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
        ("reachy_mini_conversation_app.prompts", prompts),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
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


def _assert_reachy_contract(text: str) -> None:
    low = (text or "").lower()
    assert "go_to_sleep" in text
    assert "physical" in low or "this room" in low or "motors" in low
    assert "head tracking" not in low
    assert "the head can move" not in low
    # Tool name, not user-intent phrase lists.
    for phrase in ("nap time", "goodnight"):
        assert phrase not in low
    assert "go to sleep" not in low


def test_session_instructions_is_short_reachy_contract():
    from reachy_subconscious_expression_app.conversation.reachy_prompt import (
        REACHY_SESSION_INSTRUCTIONS,
        has_reachy_contract,
        session_instructions,
    )

    text = session_instructions()
    _assert_reachy_contract(text)
    assert has_reachy_contract(text)
    assert text == REACHY_SESSION_INSTRUCTIONS
    assert len(text) < 800
    words = text.split()
    assert len(words) < 120


def test_ensure_replaces_vendor_generic_keeps_clock():
    from reachy_subconscious_expression_app.conversation.reachy_prompt import (
        ensure_reachy_contract,
        has_reachy_contract,
    )

    raw = (
        "## TOOL & MOVEMENT RULES\n"
        "The head can move (left/right/up/down/front).\n"
        "Current time is 2026-10-24T07:43:00Z.\n"
    )
    out = ensure_reachy_contract(raw)
    _assert_reachy_contract(out)
    assert has_reachy_contract(out)
    assert "2026-10-24T07:43:00Z" in out
    assert "the head can move" not in out.lower()


@pytest.mark.parametrize("scope", ("device", "lan", "cloud"))
def test_get_session_instructions_reachy_in_every_scope(lp, monkeypatch, scope):
    from reachy_subconscious_expression_app.conversation.reachy_prompt import (
        has_reachy_contract,
        install,
    )

    if scope == "device":
        monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
        monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    elif scope == "lan":
        monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope(scope)
    assert install() is True
    import reachy_mini_conversation_app.prompts as prompts
    text = prompts.get_session_instructions()
    _assert_reachy_contract(text)
    assert has_reachy_contract(text)

    h = _handler(lp)
    via_pipeline = h._get_instructions()
    _assert_reachy_contract(via_pipeline)
    dest = "device" if scope == "device" else None
    payload = h._llm_request_payload("hello there", destination=dest or scope)
    sys_msg = next(
        m["content"] for m in payload["messages"] if m["role"] == "system")
    _assert_reachy_contract(sys_msg)
    if scope == "device":
        from reachy_subconscious_expression_app.core.processing_scope import (
            approx_tokens,
        )
        assert "plain spoken" in sys_msg.lower()
        assert "markdown" in sys_msg.lower()
        assert approx_tokens(sys_msg) < 150
