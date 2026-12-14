"""Pure helper functions, constants, and SSE/tool utilities for local_pipeline."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import httpx
import numpy as np

from . import remote_stt
from ..tts.speech_text import prepare_speech_text

logger = logging.getLogger(__name__)

FALLBACK_SLEEP_LINE = "Okay, going to sleep."
FALLBACK_TOOL_LINE = "Sorry, I couldn't complete that."
FALLBACK_THINKING_LINE = "Sorry, I'm having trouble thinking right now."
_SLEEP_TOOL_NAMES = frozenset({"set_mode", "go_to_sleep"})
_SENSITIVE_ARG_KEYS = frozenset({
    "api_key", "key", "token", "password", "secret",
    "authorization", "cookie", "access_token",
})

# Wall-clock SSE budgets. Keep-alive comments and reasoning-only frames
# must not reset these (issue #153). httpx's read timeout is a backstop.
_DEFAULT_FIRST_CONTENT_S = 12.0
_DEFAULT_STREAM_DEADLINE_S = 30.0
_DEFAULT_FOLLOWUP_DEADLINE_S = 6.0

_PCM_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)
PIPECAT_MAX_DROPS_ENV = "REACHY_PIPECAT_MAX_DROPS_PER_CHAT"
DEFAULT_PIPECAT_MAX_DROPS = 3
# Peak at or below this (about -72 dBFS) is silence: Opus-decoded digital
# silence from the Pipecat track is zeros or +/- a few LSB.
PIPECAT_SILENCE_PEAK = 8


def is_last_model_try(models_to_try: list, model_candidate: str | None) -> bool:
    """True when ``model_candidate`` is the last name in the try list."""
    return bool(models_to_try) and model_candidate == models_to_try[-1]


def redact_tool_args(arguments: str) -> str:
    """JSON args for logs; tokens / keys become ``<redacted>``."""
    try:
        args = json.loads(arguments or "{}")
    except Exception:
        return "{}"
    if not isinstance(args, dict):
        return "{}"
    out: dict[str, Any] = {}
    for key, val in args.items():
        name = str(key).lower()
        if name in _SENSITIVE_ARG_KEYS or any(
            part in name for part in ("key", "token", "secret", "password")
        ):
            out[key] = "<redacted>"
        else:
            out[key] = val
    try:
        return json.dumps(out)
    except Exception:
        return "{}"


class LlmStreamDeadline(Exception):
    """Wall-clock chat SSE deadline; keep-alives do not reset it."""

    def __init__(self, which: str):
        super().__init__(which)
        self.which = str(which)


class _LlmHttpRetry(Exception):
    """Retryable HTTP status (429) with optional Retry-After."""

    def __init__(
        self,
        status: int,
        reason: str,
        *,
        retry_after: float | None = None,
        remaining_tokens: str = "",
    ):
        super().__init__(reason)
        self.status = int(status)
        self.reason = str(reason)
        self.retry_after = retry_after
        self.remaining_tokens = remaining_tokens


def _env_seconds(name: str, default: float, *, lo: float, hi: float) -> float:
    raw = os.environ.get(name)
    try:
        n = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        n = default
    return max(lo, min(float(n), hi))


def llm_first_content_s(destination: str | None = None) -> float:
    """Seconds to the first text or tool-call delta (device default 25)."""
    try:
        from ..core.processing_scope import first_content_s
        return first_content_s(destination)
    except Exception:
        return _env_seconds(
            "LOCAL_LLM_FIRST_CONTENT_S", _DEFAULT_FIRST_CONTENT_S, lo=0.05, hi=60.0,
        )


def llm_stream_deadline_s() -> float:
    """Overall wall-clock budget for one chat SSE stream (default 30)."""
    return _env_seconds(
        "LOCAL_LLM_STREAM_DEADLINE_S", _DEFAULT_STREAM_DEADLINE_S, lo=0.05, hi=120.0,
    )


def llm_followup_deadline_s() -> float:
    """Short budget for the post-tool ``tool_choice=none`` stream (default 6)."""
    return _env_seconds(
        "LOCAL_LLM_FOLLOWUP_DEADLINE_S", _DEFAULT_FOLLOWUP_DEADLINE_S, lo=0.05, hi=60.0,
    )


def llm_connect_timeout_s() -> float:
    """TCP connect budget for a chat POST (default 8)."""
    return _env_seconds("LOCAL_LLM_CONNECT_S", 8.0, lo=0.3, hi=30.0)


def llm_httpx_timeout() -> httpx.Timeout:
    """Split connect/read timeout. Wall-clock SSE deadlines still apply."""
    return httpx.Timeout(
        connect=llm_connect_timeout_s(),
        read=60.0,
        write=10.0,
        pool=5.0,
    )


def _preview_transcript(text: str, limit: int = 12) -> str:
    t = remote_stt.sanitize_tts_speaker_labels(
        remote_stt.strip_moss_tags(text or "")
    ).replace("\n", " ").strip()
    if len(t) <= limit:
        return t
    return t[:limit] + "…"


def _header_get(response, name: str) -> str:
    hdrs = getattr(response, "headers", None) or {}
    want = name.lower()
    try:
        if hasattr(hdrs, "items"):
            for key, val in hdrs.items():
                if str(key).lower() == want and val not in (None, ""):
                    return str(val).strip()
        return str(hdrs.get(name) or hdrs.get(name.title()) or "").strip()
    except Exception:
        return ""


def _parse_retry_after(value: str) -> float | None:
    raw = (value or "").strip()
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _llm_retry_from_response(response) -> _LlmHttpRetry:
    status = int(getattr(response, "status_code", 429) or 429)
    remaining = _header_get(response, "x-ratelimit-remaining-tokens")
    raw_after = _header_get(response, "retry-after")
    reason = "rate limited" if status == 429 else f"http {status}"
    logger.warning(
        "Local pipeline LLM HTTP %s remaining_tokens=%s retry_after=%s",
        status, remaining or "-", raw_after or "-",
    )
    return _LlmHttpRetry(
        status, reason,
        retry_after=_parse_retry_after(raw_after),
        remaining_tokens=remaining,
    )


def _fmt_sse_t(value: float | None) -> str:
    if value is None:
        return "-"
    return f"{value:.3f}"


async def aclose_sse(response) -> None:
    """Close the HTTP stream so a cancelled reader does not hang."""
    closer = getattr(response, "aclose", None)
    if closer is None:
        return
    try:
        await closer()
    except Exception:
        logger.debug("SSE aclose failed", exc_info=True)


def normalize_tts_text(text: str) -> str:
    """Sanitise speech text (markdown + unicode leftovers) before TTS."""
    return prepare_speech_text(text, publish=False)


def merge_tool_call_delta(acc: dict, deltas) -> None:
    """Assemble streamed ``delta.tool_calls`` fragments by index."""
    for raw in deltas or []:
        if not isinstance(raw, dict):
            continue
        try:
            idx = int(raw.get("index") or 0)
        except (TypeError, ValueError):
            idx = 0
        slot = acc.setdefault(idx, {"id": "", "name": "", "arguments": ""})
        if raw.get("id"):
            slot["id"] = str(raw["id"])
        fn = raw.get("function") or {}
        if fn.get("name"):
            slot["name"] += str(fn["name"])
        if fn.get("arguments") is not None:
            slot["arguments"] += str(fn["arguments"])


def finished_tool_calls(acc: dict) -> list[dict]:
    """Return assembled tool calls in index order."""
    out: list[dict] = []
    for idx in sorted(acc):
        slot = acc[idx]
        name = (slot.get("name") or "").strip()
        if not name:
            continue
        out.append({
            "id": slot.get("id") or f"call_{idx}",
            "name": name,
            "arguments": slot.get("arguments") or "{}",
        })
    return out


def _openai_function_tool(spec_or_tool) -> dict | None:
    """Normalize a registry spec or Tool instance to chat-completions format."""
    if spec_or_tool is None:
        return None
    if isinstance(spec_or_tool, dict):
        fn = spec_or_tool.get("function")
        if isinstance(fn, dict) and fn.get("name"):
            return {
                "type": "function",
                "function": {
                    "name": fn["name"],
                    "description": fn.get("description") or "",
                    "parameters": fn.get("parameters")
                    or {"type": "object", "properties": {}},
                },
            }
        name = spec_or_tool.get("name")
        if not name:
            return None
        return {
            "type": "function",
            "function": {
                "name": name,
                "description": spec_or_tool.get("description") or "",
                "parameters": spec_or_tool.get("parameters")
                or {"type": "object", "properties": {}},
            },
        }
    name = getattr(spec_or_tool, "name", None)
    if not name:
        return None
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": getattr(spec_or_tool, "description", "") or "",
            "parameters": getattr(spec_or_tool, "parameters_schema", None)
            or {"type": "object", "properties": {}},
        },
    }


def installed_chat_tools(*, speaker_notes: bool = True) -> list[dict]:
    """Installed conv-registry tools in OpenAI chat-completions function format."""
    tools: list[dict] = []
    seen: set[str] = set()
    try:
        from reachy_mini_conversation_app.tools import core_tools as core
        specs = list(getattr(core, "ALL_TOOL_SPECS", None) or [])
        mapping = getattr(core, "ALL_TOOLS", None) or {}
    except Exception:
        specs, mapping = [], {}
    for spec in specs:
        item = _openai_function_tool(spec)
        if item is None:
            continue
        name = item["function"]["name"]
        if name in seen:
            continue
        seen.add(name)
        tools.append(item)
    if isinstance(mapping, dict):
        for name, tool in mapping.items():
            if name in seen:
                continue
            item = _openai_function_tool(tool)
            if item is None:
                continue
            seen.add(item["function"]["name"])
            tools.append(item)
    if speaker_notes:
        note = remote_stt.TOOL_SPEAKER_NOTE
        for item in tools:
            fn = item.get("function") or {}
            desc = fn.get("description") or ""
            low = desc.lower()
            if "anonymous" in low or "[s01]" in low:
                continue
            fn["description"] = (desc.rstrip() + note).strip()
    return tools


def _try_strip_wav_header(buf: bytearray) -> tuple[bool, int | None]:
    """If ``buf`` holds a complete RIFF/WAV header, strip it.

    Returns (done, sample_rate). ``done`` is False while incomplete, or when
    the buffer is not a WAV (caller may treat it as raw PCM). Requires a real
    ``RIFF....WAVE`` prefix — never treats a stray ``data`` substring in PCM
    as a header.
    """
    if len(buf) < 12:
        return False, None
    if not (buf.startswith(b"RIFF") and buf[8:12] == b"WAVE"):
        return False, None
    sample_rate = None
    if len(buf) >= 28:
        sr = int.from_bytes(buf[24:28], "little")
        if sr in _PCM_RATES:
            sample_rate = sr
    idx = buf.find(b"data")
    if idx == -1 or len(buf) < idx + 8:
        return False, sample_rate
    del buf[: idx + 8]
    return True, sample_rate


def _pipecat_max_drops_per_chat() -> int:
    raw = (os.environ.get(PIPECAT_MAX_DROPS_ENV) or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_PIPECAT_MAX_DROPS
    except ValueError:
        return DEFAULT_PIPECAT_MAX_DROPS


def _pcm16_audible(pcm: bytes) -> bool:
    """True when a little-endian int16 frame has any sample above the floor."""
    if len(pcm) < 2:
        return False
    s = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2")
    return bool(int(s.max()) > PIPECAT_SILENCE_PEAK or int(s.min()) < -PIPECAT_SILENCE_PEAK)
