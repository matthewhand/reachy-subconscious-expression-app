"""LLM-classified sleep intent when the model skipped go_to_sleep.

No keyword matching on the user utterance. Fail closed on error.
LAN/device only — never a cloud hop.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any, Awaitable, Callable, Optional

log = logging.getLogger(__name__)

CompleteFn = Callable[[str], Awaitable[str]]

CLASSIFIER_ENV = "REACHY_SLEEP_INTENT_CLASSIFIER"

CLASSIFY_SYSTEM = (
    "Decide whether the user wants this physical robot to sleep now. "
    "Answer with JSON only: {\"sleep\": true} or {\"sleep\": false}."
)


def classifier_enabled() -> bool:
    """Opt-in extra classify hop. Default OFF — no background model call."""
    raw = (os.environ.get(CLASSIFIER_ENV) or "0").strip().lower()
    return raw in ("1", "true", "yes", "on")


def may_classify(*, scope: str | None, destination: str | None) -> bool:
    if not classifier_enabled():
        return False
    s = (scope or "").strip().lower()
    d = (destination or "").strip().lower()
    return s in ("lan", "device") and d in ("lan", "device")


def parse_sleep_verdict(text: str) -> Optional[bool]:
    s = (text or "").strip()
    if not s:
        return None
    val: Any
    try:
        val = json.loads(s)
    except Exception:
        try:
            val, _end = json.JSONDecoder().raw_decode(s)
        except Exception:
            return None
    if not isinstance(val, dict) or "sleep" not in val:
        return None
    flag = val.get("sleep")
    if flag is True or flag is False:
        return bool(flag)
    if isinstance(flag, str) and flag.lower() in ("true", "false"):
        return flag.lower() == "true"
    return None


async def classify_sleep_utterance(
    user_text: str,
    *,
    complete: CompleteFn | None = None,
    scope: str | None = None,
    destination: str | None = None,
) -> Optional[bool]:
    """Return True/False from the model, or None (fail closed)."""
    if not may_classify(scope=scope, destination=destination):
        return None
    if complete is None:
        return None
    try:
        raw = await complete(user_text)
        return parse_sleep_verdict(raw)
    except Exception:
        log.info("sleep intent classify failed; fail closed")
        return None


def classify_request_payload(user_text: str, model: str) -> dict[str, Any]:
    """Non-streaming structured yes/no body. No tools, tiny max_tokens."""
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": CLASSIFY_SYSTEM},
            {"role": "user", "content": user_text or ""},
        ],
        "max_tokens": 16,
        "stream": False,
        "tool_choice": "none",
    }


def verdict_from_chat_response(data: Any) -> Optional[bool]:
    if not isinstance(data, dict):
        return None
    choice = (data.get("choices") or [{}])[0] or {}
    msg = choice.get("message") or {}
    content = msg.get("content") or choice.get("text") or ""
    return parse_sleep_verdict(str(content))


def trigger_guardian_sleep(*, reason: str = "sleep intent") -> bool:
    """Same guardian verb ``go_to_sleep`` writes (plain, no lock)."""
    from ..core import live_contracts

    log.info("sleep intent: writing guardian sleep verb (reason=%s)", reason)
    return live_contracts.write_guardian_request(
        live_contracts.VERB_SLEEP, arg="plain")
