"""HF realtime must use HF_TOKEN only — never LiteLLM OPENAI_API_KEY."""
from __future__ import annotations

from types import SimpleNamespace

import pytest


def test_resolve_hf_bearer_prefers_config_over_env(monkeypatch):
    from reachy_mini_conversation_app import config as stock
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    monkeypatch.setattr(stock.config, "HF_TOKEN", "hf_from_config", raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_from_env")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-should-never-win")
    assert hf.resolve_hf_bearer_token() == "hf_from_config"


def test_resolve_hf_bearer_uses_env_when_config_empty(monkeypatch):
    from reachy_mini_conversation_app import config as stock
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    monkeypatch.setattr(stock.config, "HF_TOKEN", None, raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_from_env_only")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-should-never-win")
    assert hf.resolve_hf_bearer_token() == "hf_from_env_only"
    assert stock.config.HF_TOKEN == "hf_from_env_only"


def test_resolve_hf_bearer_never_falls_back_to_openai_key(monkeypatch, tmp_path):
    from reachy_mini_conversation_app import config as stock
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    monkeypatch.setattr(stock.config, "HF_TOKEN", None, raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-should-never-win")
    monkeypatch.setattr(hf.Path, "home", classmethod(lambda cls: tmp_path))

    class _NoHub:
        @staticmethod
        def get_token():
            return None

    monkeypatch.setitem(__import__("sys").modules, "huggingface_hub", _NoHub)
    assert hf.resolve_hf_bearer_token() == ""


def test_client_builder_refuses_empty_token(monkeypatch):
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    def _boom(*a, **k):
        raise AssertionError("AsyncOpenAI must not be constructed without HF token")

    monkeypatch.setattr(hf, "AsyncOpenAI", _boom)
    with pytest.raises(RuntimeError, match="HF_TOKEN is required"):
        hf._build_openai_compatible_client_from_realtime_url(
            "wss://example.hf.space/realtime",
            "",
        )


def test_client_builder_never_uses_openai_key_when_hf_missing(monkeypatch):
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-should-never-win")
    captured = {}

    class _Fake:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(hf, "AsyncOpenAI", _Fake)
    monkeypatch.setattr(
        hf,
        "parse_hf_realtime_url",
        lambda url: SimpleNamespace(
            base_url="https://example.hf.space",
            websocket_base_url="wss://example.hf.space",
            connect_query={},
            has_realtime_path=True,
        ),
    )
    with pytest.raises(RuntimeError, match="HF_TOKEN is required"):
        hf._build_openai_compatible_client_from_realtime_url(
            "wss://example.hf.space/realtime",
            None,
        )
    assert captured == {}


def test_client_builder_passes_hf_token_and_base_url(monkeypatch):
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    captured = {}

    class _Fake:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr(hf, "AsyncOpenAI", _Fake)
    monkeypatch.setattr(
        hf,
        "parse_hf_realtime_url",
        lambda url: SimpleNamespace(
            base_url="https://example.hf.space/v1",
            websocket_base_url="wss://example.hf.space",
            connect_query={"session": ["1"]},
            has_realtime_path=True,
        ),
    )
    client, q = hf._build_openai_compatible_client_from_realtime_url(
        "https://example.hf.space/v1/realtime",
        "hf_unit_test_token",
    )
    assert captured["api_key"] == "hf_unit_test_token"
    assert captured["base_url"] == "https://example.hf.space/v1"
    assert captured["websocket_base_url"] == "wss://example.hf.space"
    assert "sk-" not in captured["api_key"]
    assert q == {"session": ["1"]}
    assert client is not None


def test_resolve_rejects_sk_token_copied_into_hf_token(monkeypatch, tmp_path):
    from reachy_mini_conversation_app import config as stock
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    monkeypatch.setattr(stock.config, "HF_TOKEN", "sk-litellm-copied", raising=False)
    monkeypatch.setenv("HF_TOKEN", "sk-litellm-copied")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-copied")
    monkeypatch.setattr(hf.Path, "home", classmethod(lambda cls: tmp_path))

    class _NoHub:
        @staticmethod
        def get_token():
            return None

    monkeypatch.setitem(__import__("sys").modules, "huggingface_hub", _NoHub)
    assert hf.resolve_hf_bearer_token() == ""


def test_client_builder_refuses_sk_token(monkeypatch):
    from reachy_subconscious_expression_app.conversation import huggingface_realtime as hf

    def _boom(*a, **k):
        raise AssertionError("AsyncOpenAI must not be constructed with a sk- token")

    monkeypatch.setattr(hf, "AsyncOpenAI", _boom)
    with pytest.raises(RuntimeError, match="HF_TOKEN is required"):
        hf._build_openai_compatible_client_from_realtime_url(
            "wss://example.hf.space/realtime",
            "sk-litellm-copied",
        )
