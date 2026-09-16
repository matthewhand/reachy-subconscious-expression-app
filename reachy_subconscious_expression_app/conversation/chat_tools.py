"""Chat-completions tool loop over the shared conversation catalog.

The local STT/TTS pipeline (whisper → LLM → piper/etc.) talks to an LLM
with ``chat.completions.create``. That LLM must see the same tools as the
Realtime session. This module is the adapter: it reads
:mod:`.tool_catalog` and runs tool-call rounds until the model answers.

Realtime keeps using the vendor session ``tools=`` path. Do not fork a
second tool list here.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from . import tool_catalog

log = logging.getLogger("conversation.chat_tools")

DEFAULT_MAX_ROUNDS = 8


async def run_tool_turn(
    client: Any,
    *,
    model: str,
    messages: list[dict[str, Any]],
    deps: Any = None,
    max_rounds: int = DEFAULT_MAX_ROUNDS,
) -> dict[str, Any]:
    """One user turn: call the chat LLM, dispatch catalog tools, repeat.

    ``messages`` is mutated in place (assistant + tool results appended).
    Returns the final assistant message (the one with no ``tool_calls``),
    or the last message if ``max_rounds`` is exhausted.

    ``client`` is an OpenAI-compatible async client
    (``chat.completions.create``).
    """
    tools = tool_catalog.chat_completion_specs()
    last_msg: dict[str, Any] = {"role": "assistant", "content": ""}
    rounds = max(1, int(max_rounds))
    for round_i in range(rounds):
        kwargs: dict[str, Any] = {
            "model": model,
            "messages": messages,
        }
        if tools:
            kwargs["tools"] = tools
            kwargs["tool_choice"] = "auto"
        resp = await client.chat.completions.create(**kwargs)
        msg = resp.choices[0].message
        tool_calls = list(getattr(msg, "tool_calls", None) or [])
        if not tool_calls:
            last_msg = {
                "role": "assistant",
                "content": getattr(msg, "content", None) or "",
            }
            messages.append(last_msg)
            return last_msg

        serialized = _assistant_tool_call_message(msg, tool_calls)
        messages.append(serialized)
        for tc in tool_calls:
            name = _call_name(tc)
            raw_args = _call_args(tc)
            call_id = getattr(tc, "id", None) or (tc.get("id") if isinstance(tc, dict) else None) or f"call-{round_i}-{name}"
            log.info("local chat tool call: %s", name)
            result = await tool_catalog.dispatch(name, raw_args, deps)
            messages.append({
                "role": "tool",
                "tool_call_id": call_id,
                "content": json.dumps(result),
            })
        last_msg = serialized

    log.warning("chat tool loop hit max_rounds=%d; returning last message", rounds)
    return last_msg


def _call_name(tc: Any) -> str:
    fn = getattr(tc, "function", None)
    if fn is not None:
        name = getattr(fn, "name", None)
        if name:
            return str(name)
    if isinstance(tc, dict):
        nested = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        return str(nested.get("name") or tc.get("name") or "")
    return ""


def _call_args(tc: Any) -> str:
    fn = getattr(tc, "function", None)
    if fn is not None:
        args = getattr(fn, "arguments", None)
        if args is not None:
            return str(args)
    if isinstance(tc, dict):
        nested = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        return str(nested.get("arguments") or "{}")
    return "{}"


def _assistant_tool_call_message(msg: Any, tool_calls: list[Any]) -> dict[str, Any]:
    serialized = []
    for tc in tool_calls:
        serialized.append({
            "id": str(getattr(tc, "id", None) or (tc.get("id") if isinstance(tc, dict) else "") or ""),
            "type": "function",
            "function": {
                "name": _call_name(tc),
                "arguments": _call_args(tc),
            },
        })
    return {
        "role": "assistant",
        "content": getattr(msg, "content", None) or (msg.get("content") if isinstance(msg, dict) else None),
        "tool_calls": serialized,
    }
