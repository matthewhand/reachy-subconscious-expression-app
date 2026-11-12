"""Redact known credential fields and token shapes in diagnostic output."""

from __future__ import annotations

import re
from typing import Any

_TOKEN_PATTERNS = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}(?![A-Za-z0-9_-])"), "sk-REDACTED"),
    (re.compile(r"\bhf_[A-Za-z0-9]{30,}\b"), "hf_REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{36,}\b"), "ghp_REDACTED"),
    (re.compile(r"\bgho_[A-Za-z0-9]{36,}\b"), "gho_REDACTED"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{35}(?![A-Za-z0-9_-])"), "AIza-REDACTED"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b"),
     "JWT-REDACTED"),
)
_CREDENTIAL_CONTAINERS = {"auth", "credential", "credentials"}
_SECRET_FIELDS = {"key", "pass", "passwd"}
_SECRET_SUFFIXES = (
    "apikey", "authorization", "bearer", "password", "privatekey", "secret", "token",
)


def redact_tokens(text: str) -> str:
    """Replace known credential patterns before a diagnostic is printed."""
    for pattern, replacement in _TOKEN_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        return redact_dict(value)
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_redact_value(item) for item in value)
    if isinstance(value, str):
        return redact_tokens(value)
    return value


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Copy a diagnostic dictionary, masking credentials and keeping other fields."""
    redacted = {}
    for key, value in data.items():
        field = re.sub(r"[^a-z0-9]", "", str(key).casefold())
        if field in _CREDENTIAL_CONTAINERS and isinstance(value, dict):
            redacted[key] = redact_dict(value)
        elif (field in _CREDENTIAL_CONTAINERS or field in _SECRET_FIELDS
              or field.endswith(_SECRET_SUFFIXES)):
            redacted[key] = "[REDACTED]" if value else value
        else:
            redacted[key] = _redact_value(value)
    return redacted


def safe_repr(obj: Any, max_length: int = 200) -> str:
    """Format a diagnostic value and redact it before applying a length cap."""
    text = redact_tokens(repr(_redact_value(obj)))
    return text[:max_length] + "..." if len(text) > max_length else text
