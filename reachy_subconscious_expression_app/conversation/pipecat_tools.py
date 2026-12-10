"""Reachy's persona + tools for Pipecat voice sessions (issue #269).

The Pipecat server registers each tool Reachy sends on ``/start`` and forwards
every call over the ``chat`` data channel as an RTVI ``llm-function-call``.
Reachy runs it through the same registry dispatch the local pipeline uses
(``core.ALL_TOOLS`` via ``_dispatch_registry_tool``) and answers with an RTVI
``llm-function-call-result`` carrying the same ``tool_call_id``.
"""

from __future__ import annotations

import json
import uuid
from typing import Any, Protocol

RTVI_LABEL = "rtvi-ai"
MAX_INSTRUCTION_BYTES = 1800
MAX_RESULT_BYTES = 1000
_SPEAKER_SECTION = "## SPEAKER TAGS"


class ToolHost(Protocol):
    def instructions(self) -> str: ...

    def tools(self) -> list[dict]: ...

    async def dispatch(self, name: str, arguments: str) -> str: ...


def cap_utf8(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    if len(raw) <= limit:
        return text
    return raw[:limit].decode("utf-8", "ignore").rstrip()


def parse_function_call(message: Any) -> dict | None:
    """``{function_name, tool_call_id, args}`` for an RTVI function call."""
    if not isinstance(message, (str, bytes)):
        return None
    raw = message.decode("utf-8", "ignore") if isinstance(message, bytes) else message
    if "llm-function-call" not in raw:
        return None
    try:
        msg = json.loads(raw)
    except Exception:
        return None
    if not isinstance(msg, dict) or msg.get("label") != RTVI_LABEL:
        return None
    if msg.get("type") != "llm-function-call":
        return None
    data = msg.get("data")
    if not isinstance(data, dict):
        return None
    name, call_id = data.get("function_name"), data.get("tool_call_id")
    if not isinstance(name, str) or not name or not isinstance(call_id, str) or not call_id:
        return None
    args = data.get("args")
    return {"function_name": name, "tool_call_id": call_id,
            "args": args if isinstance(args, dict) else {}}


def _result_value(text: str) -> Any:
    try:
        value = json.loads(text)
    except Exception:
        value = text
    if not isinstance(value, (dict, str)):
        value = {"ok": True, "result": value}
    encoded = json.dumps(value, ensure_ascii=False)
    if len(encoded.encode("utf-8")) <= MAX_RESULT_BYTES:
        return value
    return {"truncated": True, "result": cap_utf8(encoded, MAX_RESULT_BYTES - 64)}


def function_call_result(call: dict, result_text: str) -> dict:
    return {
        "label": RTVI_LABEL,
        "type": "llm-function-call-result",
        "id": uuid.uuid4().hex,
        "data": {
            "function_name": call["function_name"],
            "tool_call_id": call["tool_call_id"],
            "arguments": dict(call.get("args") or {}),
            "result": _result_value(result_text),
        },
    }


class LocalPipelineToolHost:
    """Expose a ``LocalPipelineHandler``'s persona, tools and dispatch."""

    def __init__(self, handler: Any) -> None:
        self._handler = handler

    def instructions(self) -> str:
        text = self._handler._get_instructions() or ""
        # Pipecat STT does not tag speakers; drop the local diarizer guidance.
        cut = text.find(_SPEAKER_SECTION)
        if cut >= 0:
            text = text[:cut]
        return text.strip()

    def tools(self) -> list[dict]:
        if getattr(self._handler, "voice_only", False):
            return []
        from . import local_pipeline
        return list(local_pipeline.installed_chat_tools(speaker_notes=False))

    async def dispatch(self, name: str, arguments: str) -> str:
        return await self._handler._dispatch_registry_tool(name, arguments)
