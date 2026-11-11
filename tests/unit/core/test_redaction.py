"""Tests for credential redaction helpers."""

import pytest
from reachy_subconscious_expression_app.core.redaction import (
    redact_tokens,
    redact_dict,
    safe_repr,
)


def test_redact_openai_keys():
    """Verify OpenAI API keys are redacted."""
    text = "Using key sk-abc123def456ghi789jkl012mno345pqr678stu"
    result = redact_tokens(text)
    assert "sk-REDACTED" in result
    assert "sk-abc123" not in result


def test_redact_huggingface_tokens():
    """Verify HuggingFace tokens are redacted."""
    text = "Token: hf_AbCdEfGhIjKlMnOpQrStUvWxYz1234567890"
    result = redact_tokens(text)
    assert "hf_REDACTED" in result
    assert "hf_AbCdE" not in result


def test_redact_github_tokens():
    """Verify GitHub tokens are redacted."""
    text = "GitHub PAT: ghp_abc123def456ghi789jkl012mno345pqr678"
    result = redact_tokens(text)
    assert "ghp_REDACTED" in result
    assert "ghp_abc123" not in result


def test_redact_gemini_keys():
    """Verify Gemini API keys are redacted."""
    text = "Key: AIza" + "A" * 35
    result = redact_tokens(text)
    assert "AIza-REDACTED" in result
    assert "AIzaSyAbc" not in result


def test_redact_jwt_tokens():
    """Verify JWT tokens are redacted."""
    text = "JWT: eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4gRG9lIiwiaWF0IjoxNTE2MjM5MDIyfQ.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c"
    result = redact_tokens(text)
    assert "JWT-REDACTED" in result
    assert "eyJhbGciOi" not in result


def test_redact_dict_with_api_key():
    """Verify api_key field is redacted in dicts."""
    data = {
        "url": "https://api.example.com",
        "api_key": "sk-secret123456789",
        "model": "gpt-4",
    }
    result = redact_dict(data)
    assert result["url"] == "https://api.example.com"
    assert result["api_key"] == "[REDACTED]"
    assert result["model"] == "gpt-4"


def test_redact_dict_with_token():
    """Verify token field is redacted in dicts."""
    data = {
        "endpoint": "router",
        "token": "hf_secrettoken123",
        "timeout": 30,
    }
    result = redact_dict(data)
    assert result["endpoint"] == "router"
    assert result["token"] == "[REDACTED]"
    assert result["timeout"] == 30


def test_redact_dict_with_password():
    """Verify password field is redacted in dicts."""
    data = {
        "username": "admin",
        "password": "supersecret",
        "port": 8080,
    }
    result = redact_dict(data)
    assert result["username"] == "admin"
    assert result["password"] == "[REDACTED]"
    assert result["port"] == 8080


def test_redact_dict_nested():
    """Verify nested dicts are recursively redacted."""
    data = {
        "config": {
            "url": "https://api.com",
            "auth": {
                "api_key": "sk-nested-secret",
                "type": "bearer",
            }
        },
        "model": "llama-3",
    }
    result = redact_dict(data)
    assert result["config"]["url"] == "https://api.com"
    assert result["config"]["auth"]["api_key"] == "[REDACTED]"
    assert result["config"]["auth"]["type"] == "bearer"
    assert result["model"] == "llama-3"


def test_redact_dict_with_embedded_token():
    """Verify tokens embedded in string values are redacted."""
    data = {
        "command": "curl -H 'Authorization: Bearer sk-abc123def456ghi789jkl'",
        "status": "running",
    }
    result = redact_dict(data)
    assert "sk-REDACTED" in result["command"]
    assert "sk-abc123" not in result["command"]
    assert result["status"] == "running"


def test_redact_dict_empty_values():
    """Verify empty credential values are not redacted."""
    data = {
        "api_key": "",
        "token": None,
        "url": "https://api.com",
    }
    result = redact_dict(data)
    assert result["api_key"] == ""  # empty string preserved
    assert result["token"] is None  # None preserved
    assert result["url"] == "https://api.com"


def test_safe_repr_dict():
    """Verify safe_repr redacts tokens in dict repr."""
    data = {"key": "sk-secret123456789", "model": "gpt-4"}
    result = safe_repr(data)
    assert "[REDACTED]" in result
    assert "sk-secret" not in result
    assert "model" in result


def test_safe_repr_string():
    """Verify safe_repr redacts tokens in strings."""
    text = "API key is sk-abc123def456ghi789jkl012"
    result = safe_repr(text)
    assert "sk-REDACTED" in result
    assert "sk-abc123" not in result


def test_safe_repr_truncation():
    """Verify safe_repr truncates long output."""
    long_text = "x" * 500
    result = safe_repr(long_text, max_length=100)
    assert len(result) <= 103  # 100 + "..."
    assert result.endswith("...")


def test_redact_dict_case_insensitive():
    """Verify field name matching is case-insensitive and handles underscores."""
    data = {
        "API_KEY": "sk-secret1",
        "ApiKey": "sk-secret2",
        "api-key": "sk-secret3",
        "Bearer_Token": "hf-secret",
    }
    result = redact_dict(data)
    assert result["API_KEY"] == "[REDACTED]"
    assert result["ApiKey"] == "[REDACTED]"
    assert result["api-key"] == "[REDACTED]"
    assert result["Bearer_Token"] == "[REDACTED]"


def test_no_false_positives():
    """Verify legitimate text is not incorrectly redacted."""
    text = "The skeleton key opened the door. Ask me anything!"
    result = redact_tokens(text)
    assert result == text  # No changes


def test_redact_dict_preserves_non_sensitive():
    """Verify non-sensitive fields are preserved exactly."""
    data = {
        "url": "https://api.example.com/v1",
        "model": "meta-llama/Llama-3.3-70B-Instruct",
        "temperature": 0.7,
        "max_tokens": 128,
        "monkey": "visible",
        "metadata": {"version": "1.0", "env": "production"},
    }
    result = redact_dict(data)
    assert result == data  # No changes when no sensitive fields


def test_redact_prefixed_tokens_in_nested_sequence():
    key = "sk-proj-" + "a" * 30
    data = [{"OPENAI_API_KEY": "raw-key-value", "body": f"using {key}"}]
    preview = safe_repr(data, max_length=500)
    assert "raw-key-value" not in preview
    assert key not in preview
    assert "sk-REDACTED" in preview
    assert data[0]["OPENAI_API_KEY"] == "raw-key-value"
    assert key in data[0]["body"]


@pytest.mark.asyncio
async def test_llm_harness_redacts_display_without_changing_dispatch(monkeypatch, tmp_path, capsys):
    import json
    import sys
    from types import ModuleType, SimpleNamespace

    from reachy_subconscious_expression_app.llm import llm_harness

    reply_token = "sk-proj-" + "b" * 30
    args = {"api_key": "synthetic-argument-value"}
    result = [{"authorization": "synthetic-result-value"}]
    invocations = []
    tool = SimpleNamespace(name="preview_tool")
    message = SimpleNamespace(
        content=f"using {reply_token}",
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name=tool.name, arguments=json.dumps(args)))],
    )

    async def completion(**_kwargs):
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    async def dispatch(target, name, supplied_args):
        invocations.append((target, name, supplied_args))
        return result

    openai = ModuleType("openai")
    openai.AsyncOpenAI = lambda **_: SimpleNamespace(chat=SimpleNamespace(
        completions=SimpleNamespace(create=completion)))
    monkeypatch.setitem(sys.modules, "openai", openai)
    registry = ModuleType("reachy_subconscious_expression_app.integrations.mcp_registry")
    registry.MCPRegistry = lambda: SimpleNamespace(aggregated_prompt_addendum=lambda: "")
    monkeypatch.setitem(sys.modules, registry.__name__, registry)
    cold_start = ModuleType("reachy_subconscious_expression_app.behaviours.cold_start")
    cold_start.cold_start_preamble = lambda: ""
    monkeypatch.setitem(sys.modules, cold_start.__name__, cold_start)
    monkeypatch.setattr(llm_harness, "to_openai_tool_spec", lambda _: {})
    monkeypatch.setattr(llm_harness, "dispatch_tool_call", dispatch)
    monkeypatch.setenv("OPENAI_API_KEY", "fake-key")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://example.invalid")
    instructions = tmp_path / "instructions.txt"
    instructions.write_text("Respond to the synthetic prompt.")

    assert await llm_harness._llm_flow(
        tools=[tool], prompt="test prompt", persona=None,
        instructions_txt=instructions, dry_run=False,
    ) == 0
    output = capsys.readouterr().out
    assert invocations == [(tool, tool.name, args)]
    assert reply_token not in output
    assert "synthetic-argument-value" not in output
    assert "synthetic-result-value" not in output
    assert output.count("[REDACTED]") == 2
