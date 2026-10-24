"""processing_scope resolver — default cloud, live switch, per-stage, no leak."""

from __future__ import annotations

import inspect
import socket

import httpx
import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()


def test_default_is_cloud():
    assert ps.current() == "cloud"
    assert us.get(ps.SETTING_KEY) is None


def test_normalize_current_and_unknown():
    ps.set_scope("lan")
    assert ps.normalize("device") == "device"
    assert ps.normalize("CURRENT") == "lan"
    assert ps.normalize(None) is None
    assert ps.normalize("mars") is None


def test_live_switch_without_restart():
    assert ps.current() == "cloud"
    assert ps.set_scope("device") == "device"
    assert ps.current() == "device"
    assert ps.set_scope("lan") == "lan"
    assert ps.current() == "lan"
    assert ps.set_scope("cloud") == "cloud"
    assert ps.current() == "cloud"


def test_invalid_scope_refused():
    with pytest.raises(us.SettingError):
        us.set_value(ps.SETTING_KEY, "orbit")
    assert ps.current() == "cloud"


@pytest.mark.parametrize("stage,dest,device,lan,cloud", [
    ("wake_word", "device", True, True, True),
    ("vad", "device", True, True, True),
    ("vision", "device", True, True, True),
    ("stt", "device", True, True, True),
    ("stt", "lan", False, True, True),
    ("stt", "cloud", False, False, True),
    ("diarize", "lan", False, True, True),
    ("diarize", "cloud", False, False, True),
    ("chat_llm", "lan", False, True, True),
    ("chat_llm", "cloud", False, False, True),
    ("llm_fallback", "cloud", False, False, True),
    ("expression_llm", "cloud", False, False, True),
    ("tts", "device", True, True, True),
    ("tts", "lan", False, True, True),
    ("tts", "cloud", False, False, True),
    ("wake_ack", "lan", False, True, True),
    ("mcp", "lan", False, True, True),
    ("mcp", "cloud", False, False, True),
])
def test_allows_per_scope_and_stage(stage, dest, device, lan, cloud):
    ps.set_scope("device")
    assert ps.allows(stage, dest) is device
    ps.set_scope("lan")
    assert ps.allows(stage, dest) is lan
    ps.set_scope("cloud")
    assert ps.allows(stage, dest) is cloud


def test_plan_each_stage_device():
    ps.set_scope("device")
    assert ps.plan("stt").destination == "device"
    assert ps.plan("stt").allow_http is False
    assert ps.plan("chat_llm").destination == "unavailable"
    assert ps.plan("llm_fallback").destination == "unavailable"
    assert ps.plan("expression_llm").destination == "unavailable"
    assert ps.plan("diarize").destination == "unavailable"
    assert ps.plan("tts").destination == "device"
    assert ps.plan("mcp").destination == "unavailable"
    assert ps.plan("wake_word").destination == "device"
    assert ps.plan("vad").destination == "device"
    assert ps.plan("vision").destination == "device"


def test_plan_each_stage_lan():
    ps.set_scope("lan")
    assert ps.plan("stt").destination == "lan"
    assert ps.plan("chat_llm").destination == "lan"
    assert ps.plan("expression_llm").destination == "unavailable"
    assert ps.plan("diarize").destination == "lan"
    assert ps.plan("tts").destination == "lan"
    assert ps.plan("mcp").destination == "lan"


def test_plan_each_stage_cloud_is_current():
    assert ps.current() == "cloud"
    assert ps.plan("chat_llm").destination == "cloud"
    assert ps.plan("expression_llm").destination == "cloud"
    assert ps.plan("stt").allow_http is True


def test_cloud_model_markers_blocked_on_lan():
    ps.set_scope("lan")
    assert ps.model_destination("qwen3.8-27b") == "lan"
    assert ps.model_destination("gemini-3.5-flash-lite") == "cloud"
    assert ps.model_destination("gpt-4o-mini") == "cloud"
    assert ps.allows_model("chat_llm", "qwen3.8-27b") is True
    assert ps.allows_model("llm_fallback", "gemini-3.5-flash-lite") is False
    assert ps.chat_models("qwen3.8-27b", "gemini-3.5-flash-lite") == ["qwen3.8-27b"]
    assert ps.chat_models("gemini-2.5-flash", None) == []


def test_cloud_scope_allows_cloud_fallback():
    ps.set_scope("cloud")
    assert ps.chat_models("qwen3.8-27b", "gemini-3.5-flash-lite") == [
        "qwen3.8-27b", "gemini-3.5-flash-lite",
    ]


def test_classify_url_private_vs_saas():
    assert ps.classify_url("http://127.0.0.1:8000/v1") == "lan"
    assert ps.classify_url("http://localhost:9000") == "lan"
    assert ps.classify_url("http://reachy.local:8080") == "lan"
    assert ps.classify_url("https://api.openai.com/v1") == "cloud"
    assert ps.classify_url("https://huggingface.co") == "cloud"
    # Unclassified public host is treated as cloud so LAN mode cannot leak.
    assert ps.classify_url("https://example.com/v1") == "cloud"


def test_stt_mode_override_device_only():
    assert ps.stt_mode_override() is None
    ps.set_scope("device")
    assert ps.stt_mode_override() == "onboard"
    ps.set_scope("lan")
    assert ps.stt_mode_override() is None


def test_unavailable_line_once():
    ps.set_scope("device")
    first = ps.consume_unavailable_line()
    assert first == ps.DEVICE_CHAT_LINE
    assert ps.consume_unavailable_line() is None
    ps.reset_unavailable_notice()
    ps.set_scope("lan")
    # lan chat is available when a LAN model exists; line is for unavailable
    # chat_llm plan is lan, not unavailable
    assert ps.consume_unavailable_line("chat_llm") is None


def test_device_mode_makes_zero_outbound_connections(monkeypatch):
    ps.set_scope("device")
    hits: list[str] = []

    def boom(*a, **k):
        hits.append("socket")
        raise AssertionError("device scope must not open sockets")

    monkeypatch.setattr(socket, "create_connection", boom)

    orig_request = httpx.Client.request

    def http_boom(self, *a, **k):
        hits.append("httpx")
        raise AssertionError("device scope must not call httpx")

    monkeypatch.setattr(httpx.Client, "request", http_boom)

    assert ps.allows("stt", "lan") is False
    assert ps.allows("chat_llm", "lan") is False
    assert ps.allows("chat_llm", "cloud") is False
    assert ps.allows("expression_llm", "cloud") is False
    assert ps.allows("tts", "lan") is False
    assert ps.allows("diarize", "lan") is False
    assert ps.allows("mcp", "lan") is False
    assert ps.stt_mode_override() == "onboard"
    assert ps.chat_models("qwen3.8-27b", "gemini-3.5-flash-lite") == []
    assert ps.allows_url("tts", "https://api.openai.com/v1/audio/speech") is False
    assert hits == []
    # restore unused to keep linters quiet
    del orig_request


def test_lan_mode_never_calls_cloud_models():
    ps.set_scope("lan")
    assert ps.allows("chat_llm", "cloud") is False
    assert ps.allows("llm_fallback", "cloud") is False
    assert ps.allows("expression_llm", "cloud") is False
    assert ps.allows_model("llm_fallback", "gemini-3.5-flash-lite") is False
    assert ps.allows_url("tts", "https://api.openai.com/v1") is False
    assert ps.allows_url("stt", "http://127.0.0.1:9000/v1") is True


def test_prefer_local_pipeline_off_cloud():
    assert ps.prefer_local_pipeline() is False
    ps.set_scope("device")
    assert ps.prefer_local_pipeline() is True
    ps.set_scope("lan")
    assert ps.prefer_local_pipeline() is True


def test_no_lan_hosts_or_homes_in_module():
    src = inspect.getsource(ps)
    assert "10.0." not in src
    assert "192.168." not in src
    assert "/home/" not in src
