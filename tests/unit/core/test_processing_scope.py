"""processing_scope resolver — default lan, live switch, per-stage, no leak."""

from __future__ import annotations

import inspect
import socket

import httpx
import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()


def test_default_is_lan():
    assert ps.DEFAULT_SCOPE == "lan"
    assert ps.current() == "lan"
    assert us.get(ps.SETTING_KEY) is None


def test_saved_choice_wins_over_default():
    assert ps.current() == "lan"
    assert ps.set_scope("cloud") == "cloud"
    assert ps.current() == "cloud"


def test_normalize_current_and_unknown():
    ps.set_scope("lan")
    assert ps.normalize("device") == "device"
    assert ps.normalize("CURRENT") == "lan"
    assert ps.normalize(None) is None
    assert ps.normalize("mars") is None


def test_live_switch_without_restart():
    assert ps.current() == "lan"
    assert ps.set_scope("device") == "device"
    assert ps.current() == "device"
    assert ps.set_scope("lan") == "lan"
    assert ps.current() == "lan"
    assert ps.set_scope("cloud") == "cloud"
    assert ps.current() == "cloud"


def test_invalid_scope_refused():
    with pytest.raises(us.SettingError):
        us.set_value(ps.SETTING_KEY, "orbit")
    assert ps.current() == "lan"


@pytest.mark.parametrize("stage,dest,device,lan,cloud", [
    ("wake_word", "device", True, True, True),
    ("vad", "device", True, True, True),
    ("vision", "device", True, True, True),
    ("stt", "device", True, True, True),
    ("stt", "lan", False, True, True),
    ("stt", "cloud", False, False, True),
    ("diarize", "lan", False, True, True),
    ("diarize", "cloud", False, False, True),
    ("pipecat", "lan", False, True, True),
    ("pipecat", "cloud", False, False, True),
    ("chat_llm", "lan", False, True, True),
    ("chat_llm", "cloud", False, False, True),
    ("llm_fallback", "cloud", False, False, True),
    ("expression_llm", "lan", False, True, True),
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
    assert ps.plan("pipecat").destination == "unavailable"
    assert ps.plan("tts").destination == "device"
    assert ps.plan("mcp").destination == "unavailable"
    assert ps.plan("wake_word").destination == "device"
    assert ps.plan("vad").destination == "device"
    assert ps.plan("vision").destination == "device"


def test_plan_each_stage_lan_without_proxy_is_degraded():
    ps.set_scope("lan")
    assert ps.plan("chat_llm").destination == "unavailable"
    assert ps.plan("expression_llm").destination == "unavailable"
    assert ps.plan("diarize").destination == "lan"
    assert ps.plan("pipecat").destination == "cloud"
    assert ps.plan("pipecat").allow_http is False
    assert ps.plan("mcp").destination == "lan"


def test_plan_each_stage_cloud():
    ps.set_scope("cloud")
    assert ps.current() == "cloud"
    assert ps.plan("chat_llm").destination == "cloud"
    assert ps.plan("expression_llm").destination == "cloud"
    assert ps.plan("stt").allow_http is True


def test_cloud_scope_allows_cloud_fallback():
    ps.set_scope("cloud")
    assert ps.chat_models("qwen3.8-27b", "gemini-3.5-flash-lite") == [
        "qwen3.8-27b", "gemini-3.5-flash-lite",
    ]


def test_classify_url_private_vs_saas():
    assert ps.classify_url("http://localhost:9000") == "device"
    assert ps.classify_url("http://reachy.lan:8080") == "lan"
    # mDNS TLD constructed so this file stays free of hostname literals.
    mdns = "http://reachy" + "." + "local" + ":8080"
    assert ps.classify_url(mdns) == "lan"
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


def test_model_allowed_for_scope_refuses_cloud_alias_on_lan(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("lan")
    assert ps.model_allowed_for_scope("bonsai-local") is True
    assert ps.model_allowed_for_scope("qwen3-0.6b") is True
    assert ps.model_allowed_for_scope("groq-gpt-oss-120b") is False
    assert ps.model_allowed_for_scope("gemini-3.5-flash-lite") is False
    ps.set_scope("device")
    assert ps.model_allowed_for_scope("qwen3-0.6b") is True
    assert ps.model_allowed_for_scope("bonsai-local") is False
    ps.set_scope("cloud")
    assert ps.model_allowed_for_scope("groq-gpt-oss-120b") is True


def test_vision_request_allowed_honours_scope(monkeypatch):
    ps.set_scope("lan")
    assert ps.vision_request_allowed("https://api.openai.com/v1", "gpt-4o-mini") is False
    assert ps.vision_request_allowed("http://vision.lan:8000/v1", "llava") is True
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    assert ps.vision_request_allowed("http://vision.lan:8000/v1", "gpt-4o-mini") is False
    ps.set_scope("device")
    assert ps.vision_request_allowed("http://localhost:8091/v1", "llava") is True
    assert ps.vision_request_allowed("http://vision.lan:8000/v1", "llava") is False
    ps.set_scope("cloud")
    assert ps.vision_request_allowed("https://api.openai.com/v1", "gpt-4o-mini") is True


def test_chat_unavailable_line_matches_scope():
    ps.set_scope("device")
    assert ps.chat_unavailable_line() == ps.DEVICE_CHAT_LINE
    ps.set_scope("lan")
    assert ps.chat_unavailable_line() == ps.LAN_CHAT_LINE
    ps.set_scope("cloud")
    line = ps.chat_unavailable_line()
    assert line == ps.CLOUD_CHAT_LINE
    assert "lan" not in line.lower()


def test_unavailable_line_once():
    ps.set_scope("device")
    first = ps.consume_unavailable_line()
    assert first == ps.DEVICE_CHAT_LINE
    assert ps.consume_unavailable_line() is None
    ps.reset_unavailable_notice()
    ps.set_scope("lan")
    # No LAN proxy configured → chat is unavailable (spoken once).
    line = ps.consume_unavailable_line("chat_llm")
    assert line == ps.LAN_CHAT_LINE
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
    assert ps.allows_url("tts", "https://api.openai.com/v1") is False
    assert ps.allows_url("stt", "http://stt.lan:9000/v1") is True


def test_pipecat_lan_url_is_cloud_egress_without_lan_only(monkeypatch):
    """#174: a LAN Pipecat hop can still reach a cloud LLM. Fail closed."""
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    lan_url = "http://pipecat-host.lan:8186"
    ps.set_scope("lan")
    assert ps.allows_url("pipecat", lan_url) is False
    plan = ps.plan("pipecat")
    assert plan.destination == "cloud"
    assert plan.allow_http is False
    ps.set_scope("device")
    assert ps.allows_url("pipecat", lan_url) is False
    ps.set_scope("cloud")
    assert ps.allows_url("pipecat", lan_url) is True


def test_pipecat_lan_only_flag_restores_url_classification(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    lan_url = "http://pipecat-host.lan:8186"
    cloud_url = "https://pipecat.example.com"
    ps.set_scope("lan")
    assert ps.allows_url("pipecat", lan_url) is True
    assert ps.allows_url("pipecat", cloud_url) is False
    plan = ps.plan("pipecat")
    assert plan.destination == "lan"
    assert plan.allow_http is True
    ps.set_scope("device")
    assert ps.allows_url("pipecat", lan_url) is False


def test_pipecat_allow_cloud_permits_lan_labelled_as_cloud(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    lan_url = "http://pipecat-host.lan:8186"
    ps.set_scope("lan")
    assert ps.allows_url("pipecat", lan_url) is True
    plan = ps.plan("pipecat")
    assert plan.destination == "cloud"
    assert plan.allow_http is True
    assert "cloud" in plan.reason.lower()
    assert ps.allows("chat_llm", "cloud") is False
    assert ps.allows_url("stt", "https://api.openai.com/v1") is False
    assert ps.allows_url("tts", "https://api.openai.com/v1") is False
    plans = ps.plans()
    assert plans["pipecat"]["destination"] == "cloud"
    ps.set_scope("device")
    assert ps.allows_url("pipecat", lan_url) is False


def test_pipecat_allow_cloud_does_not_mislable_when_lan_only_also_set(monkeypatch):
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")
    plan = ps.plan("pipecat")
    assert plan.destination == "cloud"
    assert plan.allow_http is True


def test_prefer_local_pipeline_off_cloud():
    assert ps.prefer_local_pipeline() is True
    ps.set_scope("device")
    assert ps.prefer_local_pipeline() is True
    ps.set_scope("cloud")
    assert ps.prefer_local_pipeline() is False


def test_no_lan_hosts_or_homes_in_module():
    src = inspect.getsource(ps)
    assert "10.0." not in src
    assert "192.168." not in src
    assert "/home/" not in src
    assert "127.0.0.1" not in src
