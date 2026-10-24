"""LAN LiteLLM proxy routing: chat / STT / TTS per scope (TDD).

No private IP literals, no real LAN hostnames. Placeholders are ``.local``
or ``localhost``.
"""

from __future__ import annotations

import ipaddress

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

PROXY = "http://litellm.local:8000/v1"
DEVICE = "http://localhost:8080/v1"


def _rfc1918(a: int, b: int, c: int, d: int) -> str:
    """Build a dotted private address without a private-IP *literal* in source."""
    return str(ipaddress.IPv4Address((a << 24) | (b << 16) | (c << 8) | d))


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    for name in (
        "REACHY_LAN_BASE_URL", "REACHY_LAN_PROXY_URL", "REACHY_LAN_LLM_URL",
        "REACHY_LAN_LLM_MODEL", "REACHY_LAN_STT_MODEL", "REACHY_LAN_TTS_MODEL",
        "REACHY_LAN_TTS_VOICE", "REACHY_LAN_LLM_MODELS",
        "REACHY_LAN_LLM_FALLBACK_MODEL", "REACHY_LAN_LLM_NO_THINK",
        "REACHY_LAN_PROXY_KEY_ENV", "REACHY_DEVICE_LLM_URL",
        "REACHY_DEVICE_LLM_MODEL", "REACHY_DEVICE_LLM_PORT",
        "REACHY_DEVICE_LLM_NO_THINK", "REACHY_DEVICE_LLM_ENABLE_THINKING",
        "REACHY_DEVICE_LLM_TOOLS", "REACHY_DEVICE_LLM_MAX_TOKENS",
        "LOCAL_LLM_ENABLE_THINKING",
        "LOCAL_LLM_URL", "LOCAL_LLM_MODEL",
        "LOCAL_LLM_FALLBACK_MODEL", "LOCAL_STT_URL", "LOCAL_TTS_URL",
        "REACHY_TTS_NETWORK_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    ps.reset_device_chat_flight()


def test_classify_url_loopback_is_device():
    assert ps.classify_url("http://localhost:8080/v1") == "device"
    loopback = ipaddress.IPv4Address(0x7F000001)
    assert ps.classify_url(f"http://{loopback}:8000/v1") == "device"


def test_classify_url_private_and_local_are_lan():
    assert ps.classify_url("http://litellm.local:8000/v1") == "lan"
    assert ps.classify_url("http://hub.lan:8080/v1") == "lan"
    private = _rfc1918(10, 0, 0, 1)
    assert ps.classify_url(f"http://{private}:8000/v1") == "lan"
    rfc1918_c = _rfc1918(192, 168, 1, 9)
    assert ps.classify_url(f"http://{rfc1918_c}:9000/v1") == "lan"


def test_classify_url_public_is_cloud():
    assert ps.classify_url("https://api.openai.com/v1") == "cloud"
    assert ps.classify_url("https://example.com/v1") == "cloud"


def test_model_destination_uses_url_not_name():
    # A cloud-looking alias on the LAN proxy is still LAN.
    assert ps.model_destination("gemini-3.5-flash-lite", url=PROXY) == "lan"
    assert ps.model_destination("lan", url=PROXY) == "lan"
    assert ps.model_destination("qwen3-0.6b", url=DEVICE) == "device"
    assert ps.model_destination("gpt-4o-mini", url="https://api.openai.com/v1") == "cloud"


def test_lan_allow_list_of_proxy_aliases(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "lan,whisper-lan")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    assert "lan" in ps.lan_allow_list()
    assert ps.is_lan_alias("lan") is True
    assert ps.is_lan_alias("gemini-3.5-flash-lite") is False


def test_chat_targets_lan_uses_proxy_alias_then_device(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    ps.set_scope("lan")
    targets = ps.chat_targets()
    assert [t.destination for t in targets] == ["lan", "device"]
    assert targets[0].model == "lan"
    assert targets[0].url.startswith(PROXY.rstrip("/"))
    assert "gemini" not in {t.model for t in targets}
    assert all("10." not in t.url for t in targets)


def test_chat_targets_device_only_uses_device_endpoint(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("device")
    targets = ps.chat_targets()
    assert len(targets) == 1
    assert targets[0].destination == "device"
    assert targets[0].model == "qwen3-0.6b"


def test_chat_targets_cloud_keeps_local_llm_plus_fallback(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.8-27b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    ps.set_scope("cloud")
    models = [t.model for t in ps.chat_targets()]
    assert models == ["qwen3.8-27b", "gemini-3.5-flash-lite"]


def test_stt_targets_lan_prefers_proxy_alias(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-lan")
    monkeypatch.setenv("LOCAL_STT_URL", "http://moss.local:9002/v1")
    ps.set_scope("lan")
    targets = ps.stt_targets()
    assert targets
    assert targets[0].destination == "lan"
    assert targets[0].model == "moss-lan"
    assert targets[0].url.endswith("/audio/transcriptions")
    assert "litellm.local" in targets[0].url


def test_stt_targets_lan_falls_back_to_existing_lan_service(monkeypatch):
    monkeypatch.setenv("LOCAL_STT_URL", "http://moss.local:9002/v1")
    ps.set_scope("lan")
    targets = ps.stt_targets()
    assert targets
    assert targets[0].destination == "lan"
    assert "moss.local" in targets[0].url


def test_stt_targets_device_are_empty(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-lan")
    ps.set_scope("device")
    assert ps.stt_targets() == []


def test_stt_targets_lan_never_includes_cloud_url(monkeypatch):
    monkeypatch.setenv("LOCAL_STT_URL", "https://api.openai.com/v1")
    ps.set_scope("lan")
    assert ps.stt_targets() == []


def test_tts_targets_lan_prefers_proxy(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_PROXY_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_TTS_MODEL", "breeze-lan")
    monkeypatch.setenv("REACHY_LAN_TTS_VOICE", "alloy")
    ps.set_scope("lan")
    targets = ps.tts_targets()
    assert targets
    assert targets[0].destination == "lan"
    assert targets[0].model == "breeze-lan"
    assert targets[0].voice == "alloy"
    assert targets[0].url.endswith("/audio/speech")


def test_tts_targets_device_are_empty():
    ps.set_scope("device")
    assert ps.tts_targets() == []


def test_expression_target_follows_scope(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("lan")
    t = ps.expression_target()
    assert t is not None and t.destination == "lan" and t.model == "lan"
    ps.set_scope("device")
    t = ps.expression_target()
    assert t is not None and t.destination == "device"
    ps.set_scope("cloud")
    t = ps.expression_target()
    assert t is not None and t.destination == "cloud"


def test_expression_target_device_skips_when_unconfigured():
    ps.set_scope("device")
    assert ps.expression_target() is None


def test_expression_target_lan_falls_back_to_device(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("lan")
    t = ps.expression_target()
    assert t is not None and t.destination == "device"


def test_expression_skips_while_device_chat_in_flight(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("device")
    ps.reset_device_chat_flight()
    assert ps.expression_call_allowed() is True
    with ps.device_chat_slot("device"):
        assert ps.device_chat_in_flight() is True
        assert ps.expression_call_allowed() is False
    assert ps.expression_call_allowed() is True
    with ps.device_chat_slot("lan"):
        assert ps.expression_call_allowed() is True


def test_plan_reports_resolved_class_without_hosts(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-lan")
    monkeypatch.setenv("REACHY_LAN_TTS_MODEL", "breeze-lan")
    ps.set_scope("lan")
    chat = ps.plan("chat_llm")
    assert chat.destination == "lan"
    blob = " ".join(ps.plan(s).reason for s in ps.STAGES)
    assert "10." not in blob
    assert "192.168" not in blob
    assert "litellm.local" not in blob
    assert "localhost" not in blob
    assert ps.plan("expression_llm").destination == "lan"
    assert ps.plan("stt").destination == "lan"


def test_plan_device_chat_available_when_endpoint_configured(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", DEVICE)
    ps.set_scope("device")
    p = ps.plan("chat_llm")
    assert p.destination == "device"
    assert p.allow_http is True
    assert "localhost" not in p.reason
    assert ps.plan("expression_llm").destination == "device"


def test_plan_unavailable_when_lan_has_no_endpoint():
    ps.set_scope("lan")
    p = ps.plan("chat_llm")
    assert p.destination == "unavailable"
    line = ps.consume_unavailable_line("chat_llm")
    assert line
    assert "cloud" in line.lower() or "lan" in line.lower() or "can't" in line.lower()
    assert ps.consume_unavailable_line("chat_llm") is None


def test_proxy_key_reads_named_env_and_is_not_in_plan(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_PROXY_KEY_ENV", "REACHY_LAN_PROXY_KEY")
    monkeypatch.setenv("REACHY_LAN_PROXY_KEY", "super-secret-token")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    ps.set_scope("lan")
    assert ps.proxy_key() == "super-secret-token"
    assert ps.proxy_key_env_name() == "REACHY_LAN_PROXY_KEY"
    reasons = " ".join(ps.plan(s).reason for s in ps.STAGES)
    assert "super-secret-token" not in reasons


def test_lan_no_think_payload_is_litellm_forwardable(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_NO_THINK", "1")
    fields = ps.no_think_fields("lan")
    assert fields.get("reasoning_effort") == "none"
    assert "reasoning_effort" in (fields.get("allowed_openai_params") or [])


def test_lan_no_think_off_by_default():
    assert ps.no_think_fields("lan") == {}


def test_device_default_tools_are_tiny():
    names = ps.device_tool_names()
    assert len(names) <= 3
    assert set(names) == {"go_to_sleep", "set_volume_preference"}
    assert "stop" not in names
    allow = ps.device_tool_allow_list()
    assert "go_to_sleep" in allow
    assert "set_volume_preference" in allow


def test_device_llm_default_port_is_8091(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.delenv("REACHY_DEVICE_LLM_URL", raising=False)
    monkeypatch.delenv("REACHY_DEVICE_LLM_PORT", raising=False)
    url = ps.device_llm_url() or ""
    assert url.endswith(":8091/v1")
    assert "8080" not in url


def test_device_tools_env_replaces_default(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_TOOLS", "go_to_sleep")
    assert ps.device_tool_names() == ("go_to_sleep",)
    assert ps.device_tool_allow_list() == frozenset({"go_to_sleep"})


def test_device_system_prompt_is_under_150_tokens_and_byte_stable():
    prompt = ps.device_system_prompt()
    assert ps.approx_tokens(prompt) < 150
    assert ps.device_system_prompt() == prompt
    assert "[S01]" not in prompt
    assert "today" not in prompt.lower()


def test_device_max_tokens_default_is_60(monkeypatch):
    monkeypatch.delenv("REACHY_DEVICE_LLM_MAX_TOKENS", raising=False)
    assert ps.device_max_tokens() == 60
    monkeypatch.setenv("REACHY_DEVICE_LLM_MAX_TOKENS", "48")
    assert ps.device_max_tokens() == 48


def test_device_no_think_on_by_default():
    fields = ps.no_think_fields("device")
    assert fields.get("reasoning_effort") == "none"
    kwargs = fields.get("chat_template_kwargs") or {}
    assert kwargs.get("enable_thinking") is False


def test_device_thinking_can_be_opted_in(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_ENABLE_THINKING", "1")
    assert ps.no_think_fields("device") == {}


def test_device_sleep_stop_fast_path_is_roadmap_gap():
    # No transcript keyword matcher; wake-word stop hook is still unwired.
    assert ps.DEVICE_SLEEP_STOP_FAST_PATH is False


def test_device_first_content_default_is_longer_than_lan():
    assert ps.first_content_s("device") >= 25.0
    assert ps.first_content_s("lan") == 12.0


def test_first_content_is_per_destination_not_scope():
    """LAN fallback to the device LLM must keep the 25 s device budget."""
    assert ps.first_content_s("device") >= 25.0
    assert ps.first_content_s("lan") == 12.0


def test_saved_user_choice_wins_over_default_lan():
    assert ps.current() == "lan"
    ps.set_scope("cloud")
    assert ps.current() == "cloud"


def test_lan_scope_drops_local_llm_model_not_on_alias_list(monkeypatch):
    """A private LOCAL_LLM_URL can be a LiteLLM proxy forwarding to cloud."""
    monkeypatch.setenv("REACHY_LAN_LLM_URL", PROXY)
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local,whisper-local")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "groq-cloud-model")
    ps.set_scope("lan")
    models = [t.model for t in ps.chat_targets()]
    assert models == ["bonsai-local"]


def test_lan_scope_keeps_local_llm_model_on_alias_list(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local,other-local")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "other-local")
    ps.set_scope("lan")
    targets = ps.chat_targets()
    assert [(t.destination, t.model) for t in targets] == [("lan", "other-local")]


def test_lan_scope_keeps_loopback_local_llm_as_device(monkeypatch):
    monkeypatch.setenv("LOCAL_LLM_URL", "http://localhost:8091/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("lan")
    assert [t.destination for t in ps.chat_targets()] == ["device"]


def test_proxy_key_only_for_proxy_host(monkeypatch):
    """PR #168 review: never send the LAN proxy key to another endpoint."""
    monkeypatch.setenv("REACHY_LAN_BASE_URL", PROXY)
    monkeypatch.setenv("LOCAL_LLM_KEY", "proxy-test-key")
    assert ps.is_proxy_url("http://litellm.local:8000/v1/audio/speech")
    assert ps.key_for_url("http://litellm.local:8000/v1/audio/speech", "svc") == "proxy-test-key"
    assert ps.key_for_url("https://tts.example.com/v1/audio/speech", "svc") == "svc"
    assert ps.key_for_url("https://tts.example.com/v1/audio/speech", "") == ""


def test_cloud_scope_network_tts_keeps_its_own_key(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts import engines as eng

    ps.set_scope("cloud")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", PROXY)
    monkeypatch.setenv("LOCAL_LLM_KEY", "proxy-test-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://tts.example.com/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "cloud-tts-key")
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-1")
    monkeypatch.setattr(eng, "resolve_network_env", lambda n: __import__("os").environ.get(n, ""))
    monkeypatch.setattr(eng, "_out_dir", lambda: tmp_path)
    captured = {}

    class _OK:
        content = b"RIFFFAKE"

        def raise_for_status(self):
            pass

    import httpx
    monkeypatch.setattr(httpx, "post", lambda url, **kw: (captured.update(kw, url=url), _OK())[1])
    eng.NetworkTTSEngine().synthesize_to_wav("hello")
    assert captured["url"] == "https://tts.example.com/v1/audio/speech"
    assert captured["headers"]["Authorization"] == "Bearer cloud-tts-key"
