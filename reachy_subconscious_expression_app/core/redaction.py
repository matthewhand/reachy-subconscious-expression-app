"""Credential redaction helpers for debug output and logging.

Prevents accidental token/key leakage in logs, print statements, and error messages.
"""

import re
from typing import Any


# Patterns for common credential formats
_TOKEN_PATTERNS = [
    (re.compile(r'\b(sk-[a-zA-Z0-9]{20,})\b'), 'sk-REDACTED'),  # OpenAI keys
    (re.compile(r'\b(hf_[a-zA-Z0-9]{30,})\b'), 'hf_REDACTED'),  # HuggingFace tokens
    (re.compile(r'\b(ghp_[a-zA-Z0-9]{36,})\b'), 'ghp_REDACTED'),  # GitHub tokens
    (re.compile(r'\b(gho_[a-zA-Z0-9]{36,})\b'), 'gho_REDACTED'),  # GitHub OAuth
    (re.compile(r'\b(AIza[a-zA-Z0-9_-]{35})\b'), 'AIza-REDACTED'),  # Google API keys
    (re.compile(r'\b(eyJ[a-zA-Z0-9_-]{20,}\.eyJ[a-zA-Z0-9_-]{20,}\.[a-zA-Z0-9_-]{20,})\b'), 
     'JWT-REDACTED'),  # JWT tokens
]

# Field names that should always be redacted when printing dicts
_SENSITIVE_KEYS = {
    'api_key', 'apikey', 'token', 'bearer', 'password', 'secret',
    'key', 'authorization', 'auth', 'credentials', 'credential',
    'private_key', 'access_token', 'refresh_token',
}


def redact_tokens(text: str) -> str:
    """Redact common token patterns from a string.
    
    Args:
        text: Input string that may contain tokens
        
    Returns:
        String with tokens replaced by placeholders
        
    Example:
        >>> redact_tokens("Token: sk-abc123def456...")
        "Token: sk-REDACTED"
    """
    result = text
    for pattern, replacement in _TOKEN_PATTERNS:
        result = pattern.sub(replacement, result)
    return result


def redact_dict(data: dict[str, Any]) -> dict[str, Any]:
    """Recursively redact sensitive values from a dictionary.
    
    Args:
        data: Dictionary that may contain sensitive fields
        
    Returns:
        New dictionary with sensitive values replaced by "[REDACTED]"
        
    Example:
        >>> redact_dict({"url": "http://api.com", "api_key": "sk-secret"})
        {"url": "http://api.com", "api_key": "[REDACTED]"}
    """
    redacted = {}
    for key, value in data.items():
        key_lower = key.lower().replace('_', '').replace('-', '')
        if any(sensitive in key_lower for sensitive in _SENSITIVE_KEYS):
            redacted[key] = "[REDACTED]" if value else value
        elif isinstance(value, dict):
            redacted[key] = redact_dict(value)
        elif isinstance(value, str):
            redacted[key] = redact_tokens(value)
        else:
            redacted[key] = value
    return redacted


def safe_repr(obj: Any, max_length: int = 200) -> str:
    """Safe representation of an object with token redaction and length limit.
    
    Args:
        obj: Object to represent
        max_length: Maximum string length before truncation
        
    Returns:
        String representation with tokens redacted and length limited
    """
    if isinstance(obj, dict):
        obj = redact_dict(obj)
    
    text = repr(obj)
    text = redact_tokens(text)
    
    if len(text) > max_length:
        text = text[:max_length] + "..."
    
    return text
