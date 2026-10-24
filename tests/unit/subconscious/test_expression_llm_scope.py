"""Expression LLM follows processing_scope endpoints (TDD)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.subconscious import expression_llm as xl


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    for name in (
        "REACHY_LAN_LLM_URL", "REACHY_LAN_LLM_MODEL",
        "REACHY_DEVICE_LLM_URL", "REACHY_DEVICE_LLM_MODEL",
        "REACHY_LAN_BASE_URL", "REACHY_LAN_PROXY_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_device_chat_flight()


def test_hf_llm_uses_lan_proxy_instead_of_skipping(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    ps.set_scope("lan")
    calls = []

    def fake_openai(history, prompt, target):
        calls.append((target.destination, target.model, target.url, prompt))
        return xl.parse_llm_json_to_desire(
            '{"intent": "calm", "prosody": "calm", "intensity": 0.0}'
        )

    monkeypatch.setattr(xl, "openai_compat_expression", fake_openai)
    d = xl.hf_llm([{"role": "user", "content": "hi"}], "EXPRESS")
    assert d is not None
    assert d.intent == "calm"
    assert calls and calls[0][0] == "lan"
    assert calls[0][1] == "lan"
    assert "litellm.local" in calls[0][2]


def test_hf_llm_uses_device_endpoint(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("device")
    calls = []

    def fake_openai(history, prompt, target):
        calls.append(target.destination)
        return None

    monkeypatch.setattr(xl, "openai_compat_expression", fake_openai)
    assert xl.hf_llm([], "p") is None
    assert calls == ["device"]


def test_hf_llm_exception_under_lan_does_not_call_cloud(monkeypatch):
    import sys
    import types

    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    ps.set_scope("lan")
    posted = []

    def _boom(*a, **k):
        raise RuntimeError("expression_target exploded")

    monkeypatch.setattr(ps, "expression_target", _boom)

    class _HF:
        def __init__(self, *a, **k):
            posted.append("hf")
            raise AssertionError("lan fail-closed must not call Hugging Face")

        def chat_completion(self, *a, **k):
            posted.append("hf-call")
            raise AssertionError("lan fail-closed must not call Hugging Face")

    hub = types.ModuleType("huggingface_hub")
    hub.InferenceClient = _HF
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    assert xl.hf_llm([], "p") is None
    assert posted == []


def test_hf_llm_scope_reread_exception_is_fail_closed(monkeypatch):
    import sys
    import types

    posted = []

    def _boom(*a, **k):
        raise RuntimeError("scope unreadable")

    monkeypatch.setattr(xl, "_non_cloud_expression", _boom)
    monkeypatch.setattr(ps, "current", _boom)

    class _HF:
        def __init__(self, *a, **k):
            posted.append("hf")
            raise AssertionError("must not call Hugging Face")

        def chat_completion(self, *a, **k):
            posted.append("hf-call")
            raise AssertionError("must not call Hugging Face")

    hub = types.ModuleType("huggingface_hub")
    hub.InferenceClient = _HF
    monkeypatch.setitem(sys.modules, "huggingface_hub", hub)
    assert xl.hf_llm([], "p") is None
    assert posted == []


def test_hf_llm_skips_device_when_unconfigured(monkeypatch):
    ps.set_scope("device")
    called = []

    def boom(*a, **k):
        called.append("hf")
        return None

    monkeypatch.setattr(xl, "openai_compat_expression", boom)
    assert xl.hf_llm([], "p") is None
    assert called == []


def test_instructor_llm_lan_does_not_require_cloud(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    ps.set_scope("lan")
    called = []

    def fake_openai(history, prompt, target):
        called.append(target.destination)
        return xl.parse_llm_json_to_desire(
            '{"intent": "amused", "prosody": "energetic", "intensity": 0.4}'
        )

    monkeypatch.setattr(xl, "openai_compat_expression", fake_openai)
    monkeypatch.setattr(xl, "_call_instructor_hf", lambda *a, **k: (_ for _ in ()).throw(
        AssertionError("must not use HF instructor in lan")
    ))
    d = xl.instructor_llm([], "p")
    assert called == ["lan"]
    assert d is not None
    assert d.intent == "amused"


def test_hf_llm_skips_while_device_chat_in_flight(monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("device")
    called = []

    def boom(*a, **k):
        called.append("openai")
        return None

    monkeypatch.setattr(xl, "openai_compat_expression", boom)
    with ps.device_chat_slot("device"):
        assert xl.hf_llm([], "p") is None
    assert called == []


def test_scoped_expression_sends_no_think_for_device(monkeypatch):
    from reachy_subconscious_expression_app.core.processing_scope import ServiceTarget
    from reachy_subconscious_expression_app.subconscious import expression_llm as el

    seen: dict = {}

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {"content": "{}"}}]}

    def _post(url, headers=None, json=None, timeout=None):
        seen["body"] = json
        return _Resp()

    import httpx
    monkeypatch.setattr(httpx, "post", _post)
    monkeypatch.delenv("REACHY_DEVICE_LLM_ENABLE_THINKING", raising=False)
    t = ServiceTarget("expression_llm", "device",
                      "http://localhost:8091/v1/chat/completions", "qwen3-0.6b")
    el.openai_compat_expression([], "prompt", t)
    assert seen["body"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert seen["body"]["reasoning_effort"] == "none"


def test_openai_compat_gate_holds_when_key_lookup_fails(monkeypatch):
    """A failing key lookup must not skip the device-slot gate (#170 review)."""
    from reachy_subconscious_expression_app.core.processing_scope import ServiceTarget

    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("device")
    posted = []

    import httpx
    monkeypatch.setattr(httpx, "post", lambda *a, **k: posted.append(1))

    def _bad_key(*a, **k):
        raise RuntimeError("key lookup broke")

    monkeypatch.setattr(ps, "key_for_url", _bad_key)
    t = ServiceTarget("expression_llm", "device",
                      "http://localhost:8091/v1/chat/completions", "qwen3-0.6b")
    with ps.device_chat_slot("device"):
        assert xl.openai_compat_expression([], "p", t) is None
    assert posted == []


def test_expression_gate_fails_closed_when_target_raises(monkeypatch):
    def _boom():
        raise RuntimeError("settings unreadable")

    monkeypatch.setattr(ps, "expression_target", _boom)
    assert ps.expression_call_allowed() is True  # no chat in flight
    with ps.device_chat_slot("device"):
        assert ps.expression_call_allowed() is False


def test_device_chat_depth_is_thread_safe():
    import threading

    ps.reset_device_chat_flight()

    def _churn():
        for _ in range(2000):
            with ps.device_chat_slot("device"):
                pass

    threads = [threading.Thread(target=_churn) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert ps.device_chat_in_flight() is False
    assert ps._device_chat_depth == 0
