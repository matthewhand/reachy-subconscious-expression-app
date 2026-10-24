"""PR #168 review: tool follow-up stays on the turn's scoped endpoint.

A LAN-proxy or device turn that calls a tool must send the follow-up to the
same URL with the same destination shaping, not to ``LOCAL_LLM_URL``.
No private IP literals; hosts are ``.local`` / ``localhost`` placeholders.
"""

from __future__ import annotations

import importlib
import json
import sys

import pytest

from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

from test_tool_followup_151 import (  # noqa: E402  (same dir on sys.path)
    _FakeLLM,
    _FakeTTS,
    _clear_sleep,
    _install_report,
    _report_tool_streams,
    _stub_modules,
)

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"
PROXY = "http://litellm.local:8000/v1"
DEVICE = "http://localhost:8091/v1"


@pytest.fixture
def lp(monkeypatch, tmp_path):
    _stub_modules(monkeypatch)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    for name in ("LOCAL_LLM_URL", "LOCAL_LLM_MODEL", "LOCAL_LLM_FALLBACK_MODEL",
                 "REACHY_LAN_LLM_MODELS", "REACHY_LAN_LLM_FALLBACK_MODEL",
                 "REACHY_DEVICE_LLM_URL", "REACHY_DEVICE_LLM_MODEL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    us._cache["data"] = {}


async def _run(lp, tmp_path, monkeypatch):
    _clear_sleep(tmp_path, monkeypatch)
    core, saved = _install_report()
    calls: list[tuple[str, dict]] = []
    streams = _report_tool_streams()
    try:
        h = lp.LocalPipelineHandler(
            deps=None, llm_url="",
            tts_url="http://tts.test/v1/audio/speech",
            stt_url="http://stt.test/v1/audio/transcriptions",
            stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
        )
        h.conversation_history = [{"role": "user", "content": "what are your settings"}]

        class _Rec:
            is_closed = False

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    calls.append((str(url), kwargs.get("json") or {}))
                    return _FakeLLM(streams.pop(0))
                return _FakeTTS()

        h._http_client = _Rec()
        await h._run_llm_and_tts("what are your settings")
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)
    return calls


@pytest.mark.asyncio
async def test_lan_followup_uses_proxy_url_when_local_llm_url_unset(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    calls = await _run(lp, tmp_path, monkeypatch)
    assert len(calls) >= 2, calls
    first_url, _ = calls[0]
    follow_url, follow = calls[1]
    assert first_url.startswith("http://litellm.local:8000/v1")
    assert follow_url == first_url
    assert follow.get("model") == "bonsai-local"
    assert follow.get("tool_choice") == "none"


@pytest.mark.asyncio
async def test_device_followup_stays_on_device_endpoint(
        lp, tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("REACHY_DEVICE_LLM_TOOLS", "report_settings")
    # A private-looking LOCAL_LLM_URL must not receive the device follow-up.
    monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "cloud-backed-model")
    ps.set_scope("device")
    calls = await _run(lp, tmp_path, monkeypatch)
    assert len(calls) >= 2, calls
    assert all(u.startswith("http://localhost:8091/v1") for u, _ in calls), calls
    follow = calls[1][1]
    # Device shaping (no-think) carried into the follow-up.
    assert follow.get("chat_template_kwargs") == {"enable_thinking": False}
