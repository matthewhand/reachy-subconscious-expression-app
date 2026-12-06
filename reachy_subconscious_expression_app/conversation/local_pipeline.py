"""Local pipeline conversation handler for Reachy.

Implements ConversationHandler connecting:
  1. Audio Input & VAD (webrtcvad / RMS fallback)
  2. STT: remote primary first (``LOCAL_STT_MODEL``, default ``whisper-1``;
     MOSS diarize on the robot) with a split connect/read timeout, then
     Whisper fallback. Live ``auto`` chat does not call onboard tiny.en.
  3. LLM via local OpenAI-compatible chat completion service (streaming,
     capped ``max_tokens``, thinking off unless opted in). Wall-clock
     first-content / overall / follow-up deadlines close a stalled SSE
     stream; keep-alive comments and reasoning-only frames do not reset
     the clock (#153).
  4. TTS via Breeze TTS on audio.cpp-hub (streaming 24kHz PCM; first
     sentence starts as soon as the chunker emits it)
"""

from __future__ import annotations

import asyncio
from collections import deque
import inspect
import io
import json
import logging
import os
import re
import time
import wave
from typing import Any, Callable, Optional

from fastrtc import AdditionalOutputs
import httpx
import numpy as np
from numpy.typing import NDArray

from reachy_mini_conversation_app.conversation_handler import (
    AudioFrame,
    ConversationHandler,
    HandlerOutput,
    QueueItem,
)
from reachy_mini_conversation_app.tools.core_tools import ToolDependencies

from ..audio import mic_inject
from . import reply_audio_meter
from ..tts.network_config import normalize_tts_model, speech_url
from ..tts.speech_target import F5Health, SpeechTarget, speech_targets
from ..tts.speech_text import (
    SpeechTextSanitizer,
    looks_like_json_blob,
    prepare_speech_text,
)
from ..wakewords import pipeline_map


def is_last_model_try(models_to_try: list, model_candidate: str | None) -> bool:
    """True when ``model_candidate`` is the last name in the try list."""
    return bool(models_to_try) and model_candidate == models_to_try[-1]


try:
    from reachy_subconscious_expression_app.conscious.conv_activity import mark_conversation_activity
except Exception:
    def mark_conversation_activity() -> None:
        pass

try:
    import webrtcvad
except ImportError:
    webrtcvad = None

from . import onboard_stt, remote_stt, turn_lifecycle
from .barge_policy import CANDIDATE, SKIP, BargeConfig, BargePolicy, UtteranceStats, read_ambient
from .llm_circuit import MOMENT_LINE, get_circuit, http_backoff_s
from .transcript_hygiene import is_noise_or_filler_transcript, is_speakable_tts_text

try:
    from ..core import barge_signal
except Exception:  # pragma: no cover - keeps the pipeline importable standalone
    barge_signal = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

_PLAYBACK_SLACK_S = 0.3
_PLAYBACK_WAIT_CAP_S = 10.0
FALLBACK_SLEEP_LINE = "Okay, going to sleep."
FALLBACK_TOOL_LINE = "Sorry, I couldn't complete that."
FALLBACK_THINKING_LINE = "Sorry, I'm having trouble thinking right now."
_SLEEP_TOOL_NAMES = frozenset({"set_mode", "go_to_sleep"})
_SENSITIVE_ARG_KEYS = frozenset({
    "api_key", "key", "token", "password", "secret",
    "authorization", "cookie", "access_token",
})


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

# Wall-clock SSE budgets. Keep-alive comments and reasoning-only frames
# must not reset these (issue #153). httpx's read timeout is a backstop.
_DEFAULT_FIRST_CONTENT_S = 12.0
_DEFAULT_STREAM_DEADLINE_S = 30.0
_DEFAULT_FOLLOWUP_DEADLINE_S = 6.0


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


class SentenceChunker:
    """Buffers streaming LLM tokens and yields sentence/clause chunks split by punctuation."""

    # Punctuation: . ! ? , \n and Chinese punctuation 。 ！ ？ ， ； :
    PUNCT_SPLIT_REGEX = re.compile(r"([.!?,;\n。！？，；:])")
    # Titles / common shortenings: do not treat the period as a sentence end.
    _ABBREVS = frozenset({
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "vs", "etc",
        "st", "inc", "ltd", "no", "fig", "approx", "est", "dept",
    })

    def __init__(self, min_chunk_len: int = 2, max_buffer_chars: int = 120) -> None:
        self.min_chunk_len = min_chunk_len
        self.max_buffer_chars = max_buffer_chars
        self.buffer = ""

    def _word_before(self, punct_idx: int) -> str:
        i = punct_idx - 1
        while i >= 0 and self.buffer[i].isalpha():
            i -= 1
        return self.buffer[i + 1:punct_idx]

    def _hold_punct(self, m: re.Match[str]) -> bool:
        """True when this hit is a decimal, grouping comma, or abbreviation."""
        mark = m.group(1)
        start = m.start()
        at_end = start == len(self.buffer) - 1
        if mark in (".", ","):
            prev_digit = start > 0 and self.buffer[start - 1].isdigit()
            # Hold a trailing "1." until the next token (streamed "1.3")
            # or flush(). A finished "The answer is 3." still leaves via
            # flush() — it is not stuck in the buffer.
            if prev_digit and (at_end or self.buffer[start + 1].isdigit()):
                return True
        if mark == ".":
            word = self._word_before(start).lower()
            if word in self._ABBREVS:
                return True
        return False

    def feed(self, text: str) -> list[str]:
        """Feed a new token delta into the buffer and return any completed chunks."""
        self.buffer += text
        chunks: list[str] = []
        search_from = 0
        while True:
            m = self.PUNCT_SPLIT_REGEX.search(self.buffer, search_from)
            if not m:
                # If buffer is getting too long without punctuation, split at the last space
                if len(self.buffer) > self.max_buffer_chars:
                    last_space = self.buffer.rfind(" ")
                    if last_space > self.min_chunk_len:
                        part = self.buffer[:last_space].strip()
                        self.buffer = self.buffer[last_space:].lstrip()
                        if len(part) >= self.min_chunk_len:
                            chunks.append(part)
                        search_from = 0
                        continue
                break

            # Hold ".3" / "1." / "Dr." until more tokens arrive (issue #149).
            if self._hold_punct(m):
                if m.start() == len(self.buffer) - 1:
                    break
                search_from = m.end()
                continue

            idx = m.end()
            part = self.buffer[:idx].strip()
            self.buffer = self.buffer[idx:].lstrip()
            search_from = 0
            if len(part) >= self.min_chunk_len:
                chunks.append(part)

        return chunks

    def flush(self) -> str:
        """Flush remaining text in buffer at end of stream."""
        res = self.buffer.strip()
        self.buffer = ""
        return res


def _ms(value: float | None) -> str:
    if value is None:
        return "-"
    return str(int(round(value * 1000.0)))


def _obs_bump(name: str) -> None:
    try:
        from ..core import obs_status
        obs_status.bump(name)
    except Exception:
        pass


class TurnLatency:
    """Wall-clock stages from speech-end (turn start) to first TTS audio.

    Journal lines are greppable as ``Local pipeline latency: stage=…`` and
    never include URLs, hosts, or secrets. Issue #155 adds one structured
    ``Local pipeline turn`` summary line per turn.
    """

    def __init__(self, now: Callable[[], float], turn_id: int = 0) -> None:
        self._now = now
        self.turn_id = int(turn_id)
        self.t0 = now()
        self.stt_s: Optional[float] = None
        self.stt_backend: Optional[str] = None
        self.speakers: int = 0
        self.llm_headers_s: Optional[float] = None
        self.llm_ttft_s: Optional[float] = None
        self.llm_total_s: Optional[float] = None
        self.llm_model_id: str = "-"
        self.prompt_tokens: Optional[int] = None
        self.completion_tokens: Optional[int] = None
        self.retry: int = 0
        self.stall_s: Optional[float] = None
        self.tts_first_s: Optional[float] = None
        self.play_start: Optional[float] = None
        self.synth_ms: list[int] = []
        self.audio_s: list[float] = []
        self.tts_engine: str = "-"
        self.tts_voice: str = "-"
        self.tts_seed: str = "-"
        self.preview: str = ""
        self.diarize_speaker: Optional[int] = None
        self.diarize_age_ms: Optional[int] = None
        self.cue_start_s: Optional[float] = None
        self.filler_played_s: Optional[float] = None
        self.first_audio_s: Optional[float] = None
        self.error: Optional[str] = None
        self._obs_recorded = False

    def note_error(self, error: str) -> None:
        """Issue #205: mark this turn failed (shown in the Health pane)."""
        if not self.error:
            self.error = str(error or "error")

    def record_obs(self) -> None:
        """Issue #205: push this turn into the in-memory Health ring once."""
        if getattr(self, "_obs_recorded", False):
            return
        self._obs_recorded = True
        try:
            from ..core import obs_status
            total = self.llm_total_s
            done = obs_status.last_reply_done_mono()
            if done > self.t0 and (self.first_audio_s is not None
                                   or self.tts_first_s is not None):
                total = max(total or 0.0, done - self.t0)
            obs_status.record_turn(
                heard=self.preview, stt_s=self.stt_s, llm_ttft_s=self.llm_ttft_s,
                first_audio_s=(self.first_audio_s if self.first_audio_s is not None
                               else self.tts_first_s),
                total_s=total, error=getattr(self, "error", None),
            )
        except Exception:
            logger.debug("obs turn record failed", exc_info=True)

    def note_diarize(self, speaker_id: int | None, age_ms: int | None) -> None:
        if speaker_id is not None:
            self.diarize_speaker = int(speaker_id)
        if age_ms is not None:
            self.diarize_age_ms = int(age_ms)

    def mark_stt(self, backend: str, speakers: int | None = None) -> None:
        self.stt_s = self._now() - self.t0
        self.stt_backend = backend
        if speakers is not None:
            self.speakers = int(speakers)
        logger.info(
            "Local pipeline latency: stage=stt elapsed=%.2fs backend=%s "
            "label=%s speakers=%s",
            self.stt_s, backend, remote_stt.backend_label(backend),
            self.speakers,
        )

    def mark_llm_headers(self) -> None:
        if self.llm_headers_s is None:
            self.llm_headers_s = self._now() - self.t0

    def mark_llm_ttft(self) -> None:
        if self.llm_ttft_s is not None:
            return
        self.llm_ttft_s = self._now() - self.t0
        if self.llm_headers_s is not None:
            self.stall_s = max(0.0, self.llm_ttft_s - self.llm_headers_s)
        logger.info(
            "Local pipeline latency: stage=llm_ttft elapsed=%.2fs",
            self.llm_ttft_s,
        )

    def mark_llm_total(self) -> None:
        self.llm_total_s = self._now() - self.t0
        if self.stall_s is None:
            if self.llm_ttft_s is None:
                self.stall_s = self.llm_total_s
            elif self.llm_headers_s is not None:
                self.stall_s = max(0.0, self.llm_ttft_s - self.llm_headers_s)

    def mark_tts_first(self) -> None:
        if self.tts_first_s is not None:
            return
        self.tts_first_s = self._now() - self.t0
        if self.play_start is None:
            self.play_start = self._now()
        logger.info(
            "Local pipeline latency: stage=tts_first_chunk elapsed=%.2fs "
            "stt=%s llm_ttft=%s backend=%s",
            self.tts_first_s,
            f"{self.stt_s:.2f}s" if self.stt_s is not None else "n/a",
            f"{self.llm_ttft_s:.2f}s" if self.llm_ttft_s is not None else "n/a",
            self.stt_backend or "n/a",
        )

    def mark_cue_start(self) -> None:
        if getattr(self, "cue_start_s", None) is not None:
            return
        self.cue_start_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=cue_start elapsed=%.2fs",
            self.cue_start_s,
        )

    def mark_filler_played(self) -> None:
        if getattr(self, "filler_played_s", None) is not None:
            return
        self.filler_played_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=filler_played elapsed=%.2fs",
            self.filler_played_s,
        )

    def mark_first_audio(self) -> None:
        if getattr(self, "first_audio_s", None) is not None:
            return
        self.first_audio_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=first_audio elapsed=%.2fs",
            self.first_audio_s,
        )
        self.mark_tts_first()

    def note_sentence(self, *, synth_ms: float, audio_s: float,
                      engine: str = "", voice: str = "", seed=None) -> None:
        self.synth_ms.append(int(round(synth_ms)))
        self.audio_s.append(float(audio_s))
        if engine:
            self.tts_engine = str(engine)
        if voice:
            self.tts_voice = str(voice)
        if seed is not None and seed != "":
            self.tts_seed = str(seed)

    def emit(self) -> None:
        self.record_obs()
        synth = ",".join(str(v) for v in self.synth_ms) if self.synth_ms else "-"
        audio = ",".join(f"{v:.2f}" for v in self.audio_s) if self.audio_s else "-"
        logger.info(
            "Local pipeline turn turn_id=%s t_speech_end=%.3f stt_ms=%s "
            "backend=%s speakers=%s llm_headers_ms=%s llm_ttft_ms=%s "
            "llm_total_ms=%s model_id=%s prompt_tokens=%s completion_tokens=%s "
            "retry=%d stall_ms=%s synth_ms=%s "
            "audio_s=%s play_start=%s tts=%s voice=%s seed=%s "
            "diarize_speaker=%s diarize_age_ms=%s preview=%s",
            self.turn_id,
            self.t0,
            _ms(self.stt_s),
            self.stt_backend or "-",
            self.speakers,
            _ms(self.llm_headers_s),
            _ms(self.llm_ttft_s),
            _ms(self.llm_total_s),
            self.llm_model_id or "-",
            "-" if self.prompt_tokens is None else str(self.prompt_tokens),
            "-" if self.completion_tokens is None else str(self.completion_tokens),
            self.retry,
            _ms(self.stall_s),
            synth,
            audio,
            f"{self.play_start:.3f}" if self.play_start is not None else "-",
            self.tts_engine,
            self.tts_voice,
            self.tts_seed,
            "-" if self.diarize_speaker is None else str(self.diarize_speaker),
            "-" if self.diarize_age_ms is None else str(self.diarize_age_ms),
            self.preview or "-",
        )


class _LocalConnectionItem:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self._handler = handler

    async def create(self, **kwargs: Any) -> None:
        item = kwargs.get("item", {})
        content = item.get("content", [])
        text = ""
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and "text" in c:
                    text += c["text"]
                elif isinstance(c, str):
                    text += c
        elif isinstance(content, str):
            text = content
        role = item.get("role", "user")
        if text:
            await self._handler.inject_text(role, text)


class _LocalConnectionResponse:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self._handler = handler

    async def create(self, **kwargs: Any) -> None:
        # No-op since item.create triggers generation directly
        pass


class _LocalConnectionConversation:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self.item = _LocalConnectionItem(handler)


class _LocalConnection:
    """Duck-typed connection for conv_inject.py support."""

    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self.conversation = _LocalConnectionConversation(handler)
        self.response = _LocalConnectionResponse(handler)



_PCM_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)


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


PIPECAT_MAX_DROPS_ENV = "REACHY_PIPECAT_MAX_DROPS_PER_CHAT"
DEFAULT_PIPECAT_MAX_DROPS = 3


def _pipecat_max_drops_per_chat() -> int:
    raw = (os.environ.get(PIPECAT_MAX_DROPS_ENV) or "").strip()
    try:
        return max(0, int(raw)) if raw else DEFAULT_PIPECAT_MAX_DROPS
    except ValueError:
        return DEFAULT_PIPECAT_MAX_DROPS


# Peak at or below this (about -72 dBFS) is silence: Opus-decoded digital
# silence from the Pipecat track is zeros or +/- a few LSB.
PIPECAT_SILENCE_PEAK = 8


def _pcm16_audible(pcm: bytes) -> bool:
    """True when a little-endian int16 frame has any sample above the floor."""
    if len(pcm) < 2:
        return False
    s = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2")
    return bool(int(s.max()) > PIPECAT_SILENCE_PEAK or int(s.min()) < -PIPECAT_SILENCE_PEAK)


class LocalPipelineHandler(ConversationHandler):
    """Realtime conversation handler driving local STT, LLM, and TTS pipelines."""

    SAMPLE_RATE = 24000  # Output audio sample rate (Breeze TTS)
    INPUT_SAMPLE_RATE = 16000  # Standard input processing rate

    def __init__(
        self,
        deps: ToolDependencies | Any,
        gradio_mode: bool = False,
        instance_path: Optional[str] = None,
        startup_voice: Optional[str] = None,
        *,
        stt_url: Optional[str] = None,
        stt_fallback_url: Optional[str] = None,
        llm_url: Optional[str] = None,
        llm_model: Optional[str] = None,
        tts_url: Optional[str] = None,
        tts_model: Optional[str] = None,
        silence_duration_s: float = 0.5,
        vad_mode: int = 2,
        rms_threshold: float = 500.0,
    ) -> None:
        super().__init__(
            expected_layout="mono",
            output_sample_rate=self.SAMPLE_RATE,
            input_sample_rate=self.INPUT_SAMPLE_RATE,
        )

        self.deps = deps
        self.gradio_mode = gradio_mode
        self.instance_path = instance_path
        self._current_voice = startup_voice or "breeze"

        # Endpoints and models
        raw_stt_url = (
            stt_url
            or os.environ.get("LOCAL_STT_URL")
            or os.environ.get("LOCAL_STT_PRIMARY")
            or ""
        ).rstrip("/")
        if not raw_stt_url:
            self._stt_url = ""
        elif raw_stt_url.endswith("/audio/transcriptions"):
            self._stt_url = raw_stt_url
        else:
            self._stt_url = f"{raw_stt_url}/audio/transcriptions"

        raw_stt_fb = (
            stt_fallback_url
            or os.environ.get("LOCAL_STT_FALLBACK_URL")
            or os.environ.get("LOCAL_STT_FALLBACK")
            or ""
        ).rstrip("/")
        if not raw_stt_fb:
            self._stt_fallback_url = ""
        elif raw_stt_fb.endswith("/audio/transcriptions"):
            self._stt_fallback_url = raw_stt_fb
        else:
            self._stt_fallback_url = f"{raw_stt_fb}/audio/transcriptions"

        raw_llm_url = (llm_url or os.environ.get("LOCAL_LLM_URL") or "").rstrip("/")
        if not raw_llm_url:
            self._llm_url = ""
        elif raw_llm_url.endswith("/chat/completions"):
            self._llm_url = raw_llm_url
        else:
            self._llm_url = f"{raw_llm_url}/chat/completions"

        self._llm_model = llm_model or os.environ.get("LOCAL_LLM_MODEL", "qwen3.8-27b")
        # Unset = old primary-only retry. Example: gemini-3.5-flash-lite on
        # the same LiteLLM URL (median first token ~0.95s). Do not use the
        # auxiliary alias, and do not use gemini-3.1-flash-lite (20–33s stall).
        self._llm_fallback_model = (
            os.environ.get("LOCAL_LLM_FALLBACK_MODEL")
            or os.environ.get("LOCAL_LLM_FALLBACK")
            or None
        )

        # Issue #56 (C9): one URL builder + model normaliser shared with the
        # announcement engine (tts.network_config).
        self._tts_url = speech_url(
            tts_url
            or os.environ.get("LOCAL_TTS_URL")
            or os.environ.get("REACHY_TTS_NETWORK_URL")
            or ""
        )

        self._tts_model = normalize_tts_model(
            tts_model
            or os.environ.get("REACHY_TTS_NETWORK_MODEL")
            or os.environ.get("LOCAL_TTS_MODEL")
        )

        # Robot-wide target (audio.cpp-hub). A wake-word pipeline may route a
        # sentence elsewhere (F5) -- see wakewords.pipeline_map / speech_target.
        self._f5_health = F5Health()
        self._speech_sanitizer = SpeechTextSanitizer()
        self._llm_stream_sanitizer = SpeechTextSanitizer()

        # VAD & silence detection parameters
        self._silence_duration_s = silence_duration_s
        self._vad_mode = vad_mode
        self._rms_threshold = rms_threshold
        # 20ms at 16kHz is 320 samples = 640 bytes
        self._frame_bytes = 640
        self._frame_duration_s = 0.02
        self._silence_frame_threshold = max(1, int(self._silence_duration_s / self._frame_duration_s))

        if webrtcvad is not None:
            try:
                self.vad: Optional[webrtcvad.Vad] = webrtcvad.Vad(self._vad_mode)
            except Exception as e:
                logger.warning("Failed to initialize webrtcvad: %s, using RMS fallback", e)
                self.vad = None
        else:
            self.vad = None

        # Audio stream state
        self._vad_byte_buffer = bytearray()
        self._preroll_buffer: deque[bytes] = deque(maxlen=15)  # ~300ms pre-roll
        self._current_utterance: list[bytes] = []
        self._is_speaking = False
        self._silence_frames = 0

        # Issue #61 — barge-in / STT gating (see barge_policy + docs/BARGE_IN.md).
        self._now: Callable[[], float] = time.monotonic
        self._barge_cfg = BargeConfig.from_env()
        self._barge = BargePolicy(self._barge_cfg)
        self._utt_start_ts = 0.0
        self._utt_speech_frames = 0
        self._utt_sq_sum = 0.0
        self._utt_tts = False
        self._tts_play_until = 0.0          # monotonic: queued speech ends
        self._last_barge_ts = 0.0           # last ACCEPTED interruption
        self._last_utt_end_ts = 0.0
        self._turn_audio: Optional[bytes] = None
        self._turn_stats: Optional[UtteranceStats] = None
        self._turn_transcribed = False
        self._candidate_task: Optional[asyncio.Task[None]] = None
        self._cand_id = 0
        self._ambient_cache: tuple[float, Optional[float]] = (-1e9, None)
        try:
            from ..core.ephemeral_paths import path_for
            self._ambient_path = path_for("ambient_noise")
        except Exception:
            self._ambient_path = None

        # Queues and lifecycle
        self._running = False
        self.output_queue: asyncio.Queue[QueueItem] = asyncio.Queue()
        self._clear_queue = self._drain_output_queue
        self._current_turn_task: Optional[asyncio.Task[None]] = None
        self._turn_lat: Optional[TurnLatency] = None
        self._turn_seq = 0
        self._last_stt_backend: Optional[str] = None
        self._stt_flight_task: Optional[asyncio.Task] = None
        self._stt_flight_seq = 0
        # Issue #56 (C7): barge-in generation. Bumped on every interrupt; TTS
        # audio produced for an older generation is dropped instead of being
        # queued after the drain (cancel() only *schedules* the cancellation,
        # so a still-running TTS task could push chunks past the drain).
        self._turn_gen = 0
        self._http_client: Optional[httpx.AsyncClient] = None
        self.conversation_history: list[dict] = []
        self._http_retry_backoff_s = 0.25
        self._voice_session = None
        self._voice_fallback_spoken = False
        self._voice_path_touched_at = 0.0
        self._pipecat_pump_task: Optional[asyncio.Task[None]] = None

        # Duck-typed connection for conv_inject.py
        self._connection = _LocalConnection(self)

    @property
    def connection(self) -> _LocalConnection:
        """Return the duck-typed connection for external injection."""
        return self._connection

    def copy(self) -> LocalPipelineHandler:
        """Create a copy of this handler."""
        return LocalPipelineHandler(
            deps=self.deps,
            gradio_mode=self.gradio_mode,
            instance_path=self.instance_path,
            startup_voice=self._current_voice,
            stt_url=self._stt_url,
            stt_fallback_url=self._stt_fallback_url,
            llm_url=self._llm_url,
            llm_model=self._llm_model,
            tts_url=self._tts_url,
            tts_model=self._tts_model,
            silence_duration_s=self._silence_duration_s,
            vad_mode=self._vad_mode,
            rms_threshold=self._rms_threshold,
        )

    async def start_up(self) -> None:
        """Start the local pipeline handler."""
        self._running = True
        stt_mode = onboard_stt.stt_mode()
        logger.info(
            "LocalPipelineHandler starting up (STT mode=%s, remote=%s, LLM=%s, TTS=%s)",
            stt_mode,
            self._stt_url,
            self._llm_url,
            self._tts_url,
        )
        self._ensure_http_client()
        await self._prime_voice_mode()
        if not self._uses_pipecat_auto():
            if stt_mode == "onboard":
                # Live remote chat does not use tiny.en (issue #147).
                onboard_stt.warm_in_background()
            try:
                from . import live_diarize
                await live_diarize.start_for_conversation()
                logger.info("Local pipeline live diarize: enabled=%s", live_diarize.diarize_enabled())
            except Exception:
                logger.debug("live diarize start failed", exc_info=True)
        try:
            from ..core import obs_status
            obs_status.note_chat_start()
        except Exception:
            pass

    async def shutdown(self) -> None:
        """Shut down the local pipeline handler."""
        self._running = False
        logger.info("LocalPipelineHandler shutting down")
        try:
            from . import live_diarize
            await live_diarize.stop_for_conversation()
        except Exception:
            logger.debug("live diarize stop failed", exc_info=True)
        try:
            from . import pipecat_client
            await pipecat_client.stop_for_conversation()
        except Exception:
            logger.debug("pipecat client stop failed", exc_info=True)
        try:
            from . import haru_client
            await haru_client.stop_for_conversation()
        except Exception:
            logger.debug("haru client stop failed", exc_info=True)
        pump = getattr(self, "_pipecat_pump_task", None)
        if pump is not None and not pump.done():
            pump.cancel()
            try:
                await pump
            except (asyncio.CancelledError, Exception):
                pass
        self._pipecat_pump_task = None
        if self._current_turn_task and not self._current_turn_task.done():
            self._current_turn_task.cancel()
            try:
                await self._current_turn_task
            except asyncio.CancelledError:
                pass
        self._drain_output_queue()
        if self._http_client and getattr(self._http_client, "is_closed", False) is False:
            await self._http_client.aclose()
            self._http_client = None
        if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
            try:
                self.deps.head_wobbler.reset()
            except Exception:
                pass

    def _drain_output_queue(self) -> None:
        """Drain any pending items from the output queue (metered, #221)."""
        while not self.output_queue.empty():
            try:
                item = self.output_queue.get_nowait()
                self.output_queue.task_done()
            except Exception:
                break
            reply_audio_meter.METER.drained_item(item, "drain")

    async def emit(self) -> HandlerOutput:
        """Emit next output item (audio frame or AdditionalOutputs) to the stream."""
        try:
            return await asyncio.wait_for(self.output_queue.get(), timeout=0.1)
        except (TimeoutError, asyncio.TimeoutError):
            return None

    def _detect_speech(self, pcm_chunk_16k_bytes: bytes) -> bool:
        """Detect voice activity using webrtcvad or energy RMS fallback."""
        if self.vad is not None:
            try:
                return self.vad.is_speech(pcm_chunk_16k_bytes, 16000)
            except Exception:
                pass

        # Energy RMS fallback
        samples = np.frombuffer(pcm_chunk_16k_bytes, dtype=np.int16)
        if len(samples) == 0:
            return False
        rms = float(np.sqrt(np.mean(samples.astype(np.float32) ** 2)))
        return rms > self._rms_threshold

    @staticmethod
    def _to_pcm16_mono(audio_data: np.ndarray) -> np.ndarray:
        """Normalise a mic frame to 1-D int16 PCM.

        ``media.get_audio_sample()`` returns float32 in [-1, 1] (often stereo
        ``(N, 2)``). Casting float→int16 truncates every sample to 0, so VAD
        never fires and the robot is deaf for the whole chat. Scale floats;
        leave already-int samples alone.

        Stereo: select channel 0 only (AEC residual). Averaging L/R can
        cancel speech when ch1 carries an inverted reference (see barge_in).
        """
        arr = np.asarray(audio_data)
        if arr.ndim > 1:
            # (C, N) with C in {1,2}: take first channel along axis 0.
            if arr.shape[0] in (1, 2) and arr.shape[1] > arr.shape[0]:
                arr = arr[0]
            else:
                # (N, C) — take column 0
                arr = arr[..., 0]
        if np.issubdtype(arr.dtype, np.floating):
            return np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
        return np.asarray(arr, dtype=np.int16)

    def _uses_pipecat_auto(self) -> bool:
        from .voice_mode import MODE_AUTO

        return getattr(getattr(self, "_voice_session", None), "mode", None) == MODE_AUTO

    async def receive(self, frame: AudioFrame) -> None:
        """Receive an input audio frame and accumulate speech utterances via VAD."""
        sample_rate, audio_data = frame
        if audio_data is None or len(audio_data) == 0:
            return

        audio_data = self._to_pcm16_mono(audio_data)

        # Resample to 16kHz mono int16 if needed
        if sample_rate == 16000:
            pcm_16k = audio_data
        elif sample_rate % 16000 == 0:
            pcm_16k = audio_data[:: sample_rate // 16000]
        else:
            target_len = int(len(audio_data) * 16000 / sample_rate)
            if target_len <= 0:
                return
            orig_idx = np.linspace(0, len(audio_data) - 1, len(audio_data))
            new_idx = np.linspace(0, len(audio_data) - 1, target_len)
            pcm_16k = np.interp(new_idx, orig_idx, audio_data).astype(np.int16)

        # Test-only injection (off unless REACHY_TEST_MIC_INJECT_DIR): feeds
        # VAD/STT, live diarization and the Pipecat input track alike.
        pcm_16k = mic_inject.mix("conv", pcm_16k)
        self._vad_byte_buffer.extend(pcm_16k.tobytes())

        # Process 20ms chunks (640 bytes)
        while len(self._vad_byte_buffer) >= self._frame_bytes:
            chunk_bytes = bytes(self._vad_byte_buffer[: self._frame_bytes])
            del self._vad_byte_buffer[: self._frame_bytes]
            if not self._uses_pipecat_auto():
                try:
                    from . import live_diarize
                    live_diarize.feed(chunk_bytes)
                except Exception:
                    pass
            try:
                session = getattr(self, "_voice_session", None)
                spath = getattr(session, "path", None) if session is not None else None
                if spath == "pipecat":
                    from . import pipecat_client
                    pipecat_client.feed(chunk_bytes)
                elif spath == "haru":
                    from . import haru_client
                    haru_client.feed(chunk_bytes, mute=self._haru_echo_muted())
            except Exception:
                pass

            is_speech = self._detect_speech(chunk_bytes)
            if is_speech:
                # Heartbeat on VAD start and on an accepted utterance only
                # (_trigger_turn_processing): per-frame marks let room noise
                # the gate rejects keep the chat alive forever.
                if not self._is_speaking:
                    mark_conversation_activity()
                    self._is_speaking = True
                    self._silence_frames = 0
                    logger.info("Local pipeline: VAD started (speech)")
                    self._current_utterance = list(self._preroll_buffer)
                    self._utt_start_ts = self._now()
                    self._utt_speech_frames = 0
                    self._utt_sq_sum = 0.0
                    self._utt_tts = self._tts_playing()
                    if self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                        try:
                            self.deps.movement_manager.set_listening(True)
                        except Exception:
                            pass
                else:
                    self._silence_frames = 0
                self._current_utterance.append(chunk_bytes)
                self._note_speech_frame(chunk_bytes)

                # Cap max utterance length at 30 seconds to prevent unbounded buffering
                if len(self._current_utterance) >= 1500:
                    self._is_speaking = False
                    if self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                        try:
                            self.deps.movement_manager.set_listening(False)
                        except Exception:
                            pass
                    utterance_bytes = b"".join(self._current_utterance)
                    self._current_utterance.clear()
                    logger.info("Local pipeline: utterance hit the 30 s cap")
                    self._trigger_turn_processing(
                        utterance_bytes, stats=self._close_stats(utterance_bytes, capped=True))
            else:
                if self._is_speaking:
                    self._current_utterance.append(chunk_bytes)
                    self._silence_frames += 1
                    if self._silence_frames >= self._silence_frame_threshold:
                        # Utterance boundary reached (~500ms silence)
                        self._is_speaking = False
                        if self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                            try:
                                self.deps.movement_manager.set_listening(False)
                            except Exception:
                                pass

                        utterance_bytes = b"".join(self._current_utterance)
                        self._current_utterance.clear()

                        # Enforce min speech length (~200ms = 10 frames)
                        if len(utterance_bytes) >= 10 * self._frame_bytes:
                            dur = len(utterance_bytes) / 32000.0
                            logger.info(
                                "Local pipeline: utterance ended (%.2fs) — transcribing",
                                dur,
                            )
                            self._trigger_turn_processing(
                                utterance_bytes, stats=self._close_stats(utterance_bytes))
                        else:
                            logger.info(
                                "Local pipeline: utterance discarded (too short, %.0f ms)",
                                1000.0 * len(utterance_bytes) / 32000.0,
                            )
                else:
                    self._preroll_buffer.append(chunk_bytes)

    def _ensure_http_client(self) -> None:
        c = self._http_client
        if c is None or getattr(c, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(timeout=llm_httpx_timeout())

    async def _reset_http_client(self, why: str) -> None:
        """New client after a connect failure (proxy bounce, issue #161)."""
        old = self._http_client
        self._http_client = None
        closer = getattr(old, "aclose", None) if old is not None else None
        if closer is not None and getattr(old, "is_closed", False) is not True:
            try:
                await closer()
            except Exception:
                logger.debug("HTTP client aclose after %s failed", why, exc_info=True)
        self._ensure_http_client()
        logger.info("Local pipeline HTTP client reset (%s)", why)

    def _think_cue_policy(self) -> str:
        """``skip`` | ``motion`` | ``full`` — Pipecat must not speak the filler."""
        session = getattr(self, "_voice_session", None)
        if session is None:
            return "full"
        path = getattr(session, "path", None)
        if getattr(session, "fail_closed", False) or path == "pipecat_unavailable":
            return "skip"
        if path in ("pipecat", "haru"):
            return "motion"
        return "full"

    def _arm_think_cue(self) -> None:
        """Start the thinking cue on the shared turn lifecycle.

        Idempotent: a second call while the cue is already active (the
        pre-existing transcript hook after VAD end-of-speech) must not
        cancel and restart the filler timer. Fail-closed / unavailable
        paths skip the cue entirely. The Pipecat path is head-only and
        ends at first remote audio.
        """
        try:
            policy = self._think_cue_policy()
            if policy == "skip":
                return
            from ..expression import think_cue as _think_cue
            already = _think_cue.is_active()
            sound = False if policy == "motion" else None
            if not turn_lifecycle.note_end_of_speech(self._turn_lat, sound=sound):
                return
            if already or policy == "motion":
                return
            task = getattr(self, "_think_filler_task", None)
            if task is not None and not task.done():
                task.cancel()
            try:
                self._think_filler_task = asyncio.create_task(
                    self._think_filler_watch(self._turn_gen))
            except RuntimeError:
                self._think_filler_task = None
        except Exception:
            logger.debug("think-cue start failed", exc_info=True)

    async def _think_filler_watch(self, gen: int) -> None:
        try:
            from ..expression import think_cue as _think_cue
            await asyncio.sleep(_think_cue.filler_delay_s())
            if not self._is_current_gen(gen):
                return
            # Playback blocks for the clip length (aplay / media sleep). Run it
            # off the event loop so mic frames, barge-in and the LLM stream
            # keep flowing while the filler plays.
            await asyncio.to_thread(
                _think_cue.maybe_play_filler, lat=self._turn_lat)
        except asyncio.CancelledError:
            return
        except Exception:
            logger.debug("think-cue filler watch failed", exc_info=True)

    async def _yield_think_filler(self) -> None:
        """Wait briefly for a short leftover filler, else cut it (max ~300 ms)."""
        try:
            from ..expression import think_cue as _think_cue
            rem = _think_cue.filler_remaining_s()
            if rem <= 0:
                return
            if rem <= _think_cue.REPLY_FILLER_YIELD_S:
                await asyncio.sleep(rem)
            else:
                _think_cue.cut_filler()
        except Exception:
            logger.debug("think-cue yield for reply failed", exc_info=True)

    def _stop_think_cue(self, reason: str) -> None:
        try:
            if reason == "first_audio":
                turn_lifecycle.note_first_audio(self._turn_lat)
            else:
                turn_lifecycle.note_turn_cancelled(reason)
        except Exception:
            logger.debug("think-cue stop failed", exc_info=True)
        task = getattr(self, "_think_filler_task", None)
        if task is not None and not task.done():
            task.cancel()

    def stop_turn(self, reason: str = "stop-word") -> None:
        """End the active turn via the non-LLM stop path (#302).

        Wired to the wake-word listener's ``on_stop`` hook so a local-pipeline
        turn can be ended by voice without the LLM calling a tool and without
        keyword-matching the chat transcript. Safe to call when no turn is
        active (it simply bumps the generation and drains).
        """
        try:
            self._interrupt_active_turn(reason)
        except Exception:
            logger.debug("stop_turn failed (non-fatal)", exc_info=True)

    def _interrupt_active_turn(self, why: str) -> None:
        """Barge-in: invalidate + cancel the active turn and drop its audio.

        Issue #56 (C7): bump the generation FIRST so any TTS chunk the old
        turn is still producing is discarded, cancel the turn (whose TTS task
        is cancelled with it, not awaited), drain now and once more on the
        next loop tick to catch anything already in flight."""
        self._turn_gen += 1
        self._tts_play_until = 0.0
        self._set_reply_playback(False)
        self._stop_think_cue("barge-in")
        if barge_signal is not None:
            barge_signal.note_turn_cancelled()
        task = self._current_turn_task
        if task and not task.done():
            logger.info("Local pipeline: %s; cancelling active turn.", why)
            task.cancel()
        self._drain_output_queue()
        try:
            from . import pipecat_client
            pipecat_client.get_client().drop_remote_pcm()
        except Exception:
            pass
        try:
            asyncio.get_running_loop().call_soon(self._drain_audio_only)
        except RuntimeError:
            pass
        if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
            try:
                self.deps.head_wobbler.reset()
            except Exception:
                pass

    def _drain_audio_only(self) -> None:
        """Drop queued audio frames but keep transcript items (user text)."""
        keep: list[Any] = []
        while not self.output_queue.empty():
            try:
                item = self.output_queue.get_nowait()
                self.output_queue.task_done()
            except Exception:
                break
            if isinstance(item, AdditionalOutputs):
                keep.append(item)
            else:
                reply_audio_meter.METER.drained_item(item, "barge")
        for item in keep:
            self.output_queue.put_nowait(item)

    def _is_current_gen(self, gen: Optional[int]) -> bool:
        return gen is None or gen == self._turn_gen

    # ---- Issue #61: utterance measurement + barge-in gating ---------------

    def _note_speech_frame(self, chunk_bytes: bytes) -> None:
        try:
            s = np.frombuffer(chunk_bytes, dtype=np.int16).astype(np.float32)
            self._utt_sq_sum += float(np.mean(s * s)) if s.size else 0.0
            self._utt_speech_frames += 1
        except Exception:
            pass

    def _close_stats(self, utterance_bytes: bytes, capped: bool = False) -> UtteranceStats:
        now = self._now()
        return UtteranceStats(
            duration_s=len(utterance_bytes) / 32000.0,
            speech_frames=self._utt_speech_frames,
            sq_sum=self._utt_sq_sum,
            tts_overlap=bool(self._utt_tts or self._tts_playing(now)),
            capped=capped,
            start_ts=self._utt_start_ts or now,
            end_ts=now,
        )

    def _tts_playing(self, now: Optional[float] = None) -> bool:
        """Reachy's queued reply audio has not finished playing yet."""
        t = self._now() if now is None else now
        if t < self._tts_play_until + 0.3:
            return True
        if barge_signal is None:
            return False
        try:
            return bool(barge_signal.own_speech_playing(t))
        except Exception:
            return False

    def _turn_active(self) -> bool:
        return bool(self._current_turn_task and not self._current_turn_task.done())

    def _ambient_level(self, now: float) -> Optional[float]:
        ts, val = self._ambient_cache
        if now - ts < 2.0:
            return val
        val = None
        if self._ambient_path is not None:
            val = read_ambient(self._ambient_path, self._barge_cfg.ambient_stale_s)
        self._ambient_cache = (now, val)
        return val

    def _note_barge(self, kind: str) -> None:
        if barge_signal is not None:
            try:
                barge_signal.note_barge_event(kind)
            except Exception:
                pass

    def _begin_turn_latency(self) -> TurnLatency:
        prev = getattr(self, "_turn_lat", None)
        if prev is not None and hasattr(prev, "record_obs"):
            prev.record_obs()  # Pipecat turns never reach emit()
        self._turn_seq = int(getattr(self, "_turn_seq", 0) or 0) + 1
        self._turn_lat = TurnLatency(self._now, turn_id=self._turn_seq)
        return self._turn_lat

    def _drop_failed_user_turn(self) -> None:
        """Leave chat history unchanged when the LLM call failed."""
        lat = getattr(self, "_turn_lat", None)
        if lat is not None and hasattr(lat, "note_error"):
            lat.note_error("chat model unavailable")
        if not self.conversation_history:
            return
        last = self.conversation_history[-1]
        if isinstance(last, dict) and last.get("role") == "user":
            self.conversation_history.pop()

    def _start_audio_turn(self, audio_bytes: bytes, stats: Optional[UtteranceStats]) -> None:
        self._turn_audio = audio_bytes
        self._turn_stats = stats
        self._turn_transcribed = False
        self._begin_turn_latency()
        self._arm_think_cue()
        self._current_turn_task = asyncio.create_task(self._process_turn(audio_bytes))

    def _haru_owns_turn(self) -> bool:
        session = getattr(self, "_voice_session", None)
        return getattr(session, "path", None) in ("haru", "haru_unavailable")

    def _trigger_turn_processing(self, audio_bytes: bytes, stats: Optional[UtteranceStats] = None) -> None:
        """Route one closed utterance (issue #61).

        Idle: start a turn unless it is too quiet to be speech worth
        transcribing. Busy (a turn running or Reachy's audio still playing):
        never cancel on VAD alone — merge a continuation, or transcribe the
        utterance as a *candidate* and interrupt only for real words that are
        long and loud enough, at most once per debounce window.
        ``REACHY_BARGE_ENABLED=0`` restores the legacy always-interrupt path.
        """
        if self._uses_pipecat_auto():
            # The remote pipeline already received the full stream, including
            # interruptions. Never open a second local/remote STT request here.
            if self._voice_session.path == "pipecat":
                mark_conversation_activity()
            return
        if not self._barge_cfg.enabled:
            mark_conversation_activity()
            if self._turn_active():
                self._interrupt_active_turn("user interrupted previous turn")
            self._start_audio_turn(audio_bytes, stats)
            return

        now = self._now()
        if stats is None:
            stats = UtteranceStats.from_pcm(audio_bytes, frame_bytes=self._frame_bytes, now=now)
            stats.tts_overlap = self._tts_playing(now)
        prev_end = self._last_utt_end_ts
        self._last_utt_end_ts = stats.end_ts or now

        # Merge: the previous utterance is a short fragment with no transcript
        # yet and this one followed it closely — one sentence with a pause,
        # not a barge-in. A complete-enough first clip keeps its STT running
        # (#61 TV gate still applies to the follow-up via decide() below).
        if (self._turn_active() and not self._turn_transcribed
                and self._turn_audio is not None and self._turn_stats is not None
                and self._turn_stats.duration_s + stats.duration_s < 30.0):
            if self._barge.should_merge(self._turn_stats, stats, prev_end=prev_end):
                merged_audio = self._turn_audio + audio_bytes
                merged_stats = self._turn_stats.merged(stats)
                logger.info(
                    "Local pipeline: merging back-to-back utterance (%.2fs + %.2fs) "
                    "— restarting STT on the joined audio",
                    self._turn_stats.duration_s, stats.duration_s)
                mark_conversation_activity()
                self._interrupt_active_turn("merged back-to-back utterance")
                self._start_audio_turn(merged_audio, merged_stats)
                return
            if (self._barge_cfg.merge_s > 0
                    and self._turn_stats.duration_s >= self._barge_cfg.merge_max_first_s):
                logger.info(
                    "Local pipeline: not merging (first %.2fs >= %.2fs) "
                    "— current STT continues",
                    self._turn_stats.duration_s, self._barge_cfg.merge_max_first_s,
                )

        busy = self._turn_active() or self._tts_playing(now)
        decision = self._barge.decide(stats, busy=busy, ambient=self._ambient_level(now),
                                      now=now, last_barge_ts=self._last_barge_ts)
        if decision.action == SKIP:
            logger.info("Local pipeline: utterance %.2fs not transcribed — %s",
                        stats.duration_s, decision.describe())
            if busy:
                self._note_barge("rejected")
            return
        mark_conversation_activity()
        if decision.action == CANDIDATE:
            # Haru already received these frames. Only the local voice path
            # transcribes interruptions and generates a second response.
            if self._haru_owns_turn():
                return
            logger.info("Local pipeline: possible barge-in (%.2fs) — transcribing "
                        "without interrupting: %s", stats.duration_s, decision.describe())
            self._cand_id += 1
            cid = self._cand_id
            self._candidate_task = asyncio.create_task(
                self._process_candidate(audio_bytes, stats, cid))
            return
        self._start_audio_turn(audio_bytes, stats)

    async def _process_candidate(self, audio_bytes: bytes, stats: UtteranceStats, cid: int) -> None:
        """STT a possible barge-in; interrupt only if it carries real words."""
        try:
            if self._haru_owns_turn():
                return
            wav_bytes = self._pcm_to_wav(audio_bytes, sample_rate=16000)
            transcript = await self._transcribe_audio(
                wav_bytes, gen=self._turn_gen, is_current=lambda: cid == self._cand_id)
            if cid != self._cand_id or self._haru_owns_turn():
                return
            transcript = (transcript or "").strip()
            now = self._now()
            if not (self._turn_active() or self._tts_playing(now)):
                # Reachy finished meanwhile: an ordinary turn, no interrupt.
                if transcript and not is_noise_or_filler_transcript(transcript):
                    self._turn_audio, self._turn_stats = audio_bytes, stats
                    self._turn_transcribed = True
                    self._current_turn_task = asyncio.create_task(
                        self._respond_to_transcript(transcript))
                elif transcript:
                    logger.info(
                        "Local pipeline: STT noise/filler (chars=%d); skipping turn",
                        len(transcript.strip()),
                    )
                return
            ok, why = self._barge.accept_transcript(
                transcript, now=now, last_barge_ts=self._last_barge_ts)
            if not ok:
                logger.info("Local pipeline: barge-in rejected (%s) — reply continues", why)
                self._note_barge("rejected")
                return
            logger.info("Local pipeline: barge-in accepted (%s, %.2fs, level=%.4f)",
                        why, stats.duration_s, stats.level)
            self._note_barge("interrupt")
            self._last_barge_ts = now
            self._interrupt_active_turn("user interrupted previous turn")
            if is_noise_or_filler_transcript(transcript):
                logger.info(
                    "Local pipeline: STT noise/filler (chars=%d); skipping turn",
                    len(transcript.strip()),
                )
                return
            self._turn_audio, self._turn_stats = audio_bytes, stats
            self._turn_transcribed = True
            self._current_turn_task = asyncio.create_task(self._respond_to_transcript(transcript))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning("Local pipeline: barge-in candidate failed: %s", e, exc_info=True)

    _VOICE_PATH_REFRESH_S = 20.0

    def _touch_voice_path(self, *, force: bool = False) -> None:
        """Refresh the live voice_path contract while a session is running.

        ``/routing`` and ``/state`` treat a missing/dead-pid file as stale.
        Age alone used to flip a conversation longer than 60 s to unknown;
        rewrite about every 20 s (and keep the writer pid in the file) so a
        long session stays visible.
        """
        now = time.monotonic()
        last = float(getattr(self, "_voice_path_touched_at", 0.0) or 0.0)
        if not force and last and (now - last) < self._VOICE_PATH_REFRESH_S:
            return
        session = getattr(self, "_voice_session", None)
        path = getattr(session, "path", None) if session is not None else None
        if not path:
            return
        try:
            from . import voice_mode
            if getattr(session, "mode", None) == voice_mode.MODE_AUTO and path == "pipecat":
                from dataclasses import asdict
                from . import pipecat_client

                client = pipecat_client.get_client()
                if client.ready:
                    catalog = asdict(client.catalog) if client.catalog is not None else {"legacy": True}
                    voice_mode.record_voice_path(
                        str(path), reason="live", pipeline_catalog=catalog, pipeline_error=client.failure,
                    )
            else:
                voice_mode.record_voice_path(str(path), reason="live")
        except Exception:
            return
        self._voice_path_touched_at = now

    def _prime_voice_session(self):
        """Read voice_mode plus an explicit saved wake pipeline; default local."""
        try:
            from . import voice_mode
            self._voice_session = voice_mode.resolve_session_with_saved_profile()
            logger.info(
                "Local pipeline voice_mode=%s path=%s",
                self._voice_session.mode, self._voice_session.path,
            )
        except Exception:
            self._voice_session = None
            logger.debug("voice_mode resolve failed", exc_info=True)

    def _playback_allowed(self) -> bool:
        """Refuse reply audio while e-stopped, sleep-locked, or SLEEPING.

        Barge-in is handled separately (``_turn_gen`` and queue drain).
        Quiet hours block only the optional spoken fallback, not a
        user-initiated reply at night volume.
        """
        try:
            from ..behaviours import estop_latch
            if estop_latch.is_latched():
                return False
        except Exception:
            pass
        try:
            from ..behaviours import sleep_lock
            if sleep_lock.is_locked():
                return False
        except Exception:
            pass
        try:
            from ..core.live_contracts import read_guardian_state
            gs = read_guardian_state()
            if isinstance(gs, dict) and str(gs.get("state") or "").upper() == "SLEEPING":
                return False
        except Exception:
            pass
        return True

    def _pipecat_playback_gate(self):
        """``_playback_allowed`` re-checked at most every 0.25 s.

        Pipecat reply frames arrive every 20 ms; reading the e-stop, sleep-lock
        and guardian-state files per frame starved the conversation loop under
        GIL contention (see core.throttled_check). A block takes effect within
        0.25 s; barge-in is still immediate via ``_turn_gen``.
        """
        gate = getattr(self, "_pipecat_gate", None)
        if gate is None:
            from ..core.throttled_check import ThrottledCheck
            gate = ThrottledCheck(lambda: self._playback_allowed(), interval_s=0.25)
            self._pipecat_gate = gate
        return gate

    def _fallback_playback_allowed(self) -> bool:
        """Spoken fallback is opt-in and never plays while asleep or at night."""
        if not self._playback_allowed():
            return False
        try:
            from ..audio import night_volume
            if night_volume.status().get("phase") == "night":
                return False
        except Exception:
            pass
        return True

    async def _speak_voice_fallback_once(self) -> None:
        session = getattr(self, "_voice_session", None)
        line = getattr(session, "speak", None) if session is not None else None
        if not line or getattr(self, "_voice_fallback_spoken", False):
            return
        if not self._fallback_playback_allowed():
            logger.info("voice fallback line skipped (asleep/locked/e-stop/quiet)")
            return
        self._voice_fallback_spoken = True
        await self._stream_tts_sentence(prepare_speech_text(line))

    async def _speak_unavailable_line(self, line: str) -> None:
        if not line or not self._fallback_playback_allowed():
            if line and not self._fallback_playback_allowed():
                logger.info("unavailable line skipped (asleep/locked/e-stop/quiet)")
            return
        await self._stream_tts_sentence(line)

    async def _queue_pipecat_playback(
        self, pcm: bytes, sample_rate: int, gen: Optional[int] = None,
    ) -> None:
        """Play inbound Pipecat PCM on the existing reply queue (48 kHz → out)."""
        if not pcm:
            return
        meter = reply_audio_meter.METER
        n_in, sr_in = len(pcm) // 2, int(sample_rate or 48000)
        if not self._pipecat_playback_gate()():
            meter.skipped(n_in, sr_in, "playback_not_allowed")
            return
        if not self._is_current_gen(gen):
            meter.skipped(n_in, sr_in, "stale_gen")
            return
        samples = np.frombuffer(pcm, dtype=np.int16)
        src = int(sample_rate or 48000)
        dst = int(self.SAMPLE_RATE)
        if src != dst and samples.size:
            try:
                from .live_diarize import resample_pcm16_mono
                out = resample_pcm16_mono(samples.tobytes(), src, dst)
                samples = np.frombuffer(out, dtype=np.int16)
                src = dst
            except Exception:
                target_len = max(1, int(round(samples.size * dst / float(src))))
                idx = np.linspace(0, samples.size - 1, target_len)
                samples = np.interp(idx, np.arange(samples.size), samples.astype(np.float32)).astype(np.int16)
                src = dst
        if samples.size == 0:
            meter.skipped(n_in, sr_in, "empty_after_resample")
            return
        chunk = samples.reshape(1, -1)
        mark_conversation_activity()
        await self.output_queue.put((src, chunk))
        meter.queued(int(samples.size), src)
        self._note_tts_queued(int(samples.size), src)

    def _mark_pipecat_unavailable(self, reason: str) -> None:
        from . import voice_mode
        mode = getattr(getattr(self, "_voice_session", None), "mode", voice_mode.MODE_PIPECAT)
        error = "connection"
        if mode == voice_mode.MODE_AUTO:
            from . import pipecat_client

            error = pipecat_client.get_client().failure or error
        self._voice_session = voice_mode.unavailable_pipecat_session(
            reason, mode=mode, pipeline_error=error,
        )

    async def _abandon_dead_pipecat(self, reason: str) -> None:
        """Reconnect failed: leave chat. Never sit LISTENING with Pipecat dead."""
        from . import voice_mode
        logger.error(
            "pipecat connection dropped — leaving chat via sleep (%s); "
            "not falling back to local",
            reason,
        )
        self._mark_pipecat_unavailable(reason)
        try:
            voice_mode.request_sleep_after_pipecat_drop(reason=reason)
        except Exception:
            logger.exception("pipecat drop: sleep request failed")
        # Do not block recovery on TTS. The ERROR log + sleep verb is
        # the contract; PIPECAT_DROP_LINE is for an opt-in speaker.

    def _haru_echo_muted(self) -> bool:
        """Send silence to Haru while Reachy's speaker plays its reply.

        Haru is full duplex and hears whatever the mic hears; without
        headphones it would answer itself. ``REACHY_HARU_ECHO_GATE=0`` turns
        this off (barge-in over Haru's speech then works, with echo).
        """
        if (os.environ.get("REACHY_HARU_ECHO_GATE") or "1").strip().lower() in ("0", "false", "off", "no"):
            return False
        try:
            return float(getattr(self, "_tts_play_until", 0.0) or 0.0) > self._now()
        except Exception:
            return False

    async def _abandon_dead_haru(self, reason: str) -> None:
        from . import voice_mode
        logger.error("haru connection dropped — leaving chat via sleep (%s)", reason)
        self._voice_session = voice_mode.unavailable_haru_session(reason)
        try:
            voice_mode.request_sleep_after_pipecat_drop(reason=reason)
        except Exception:
            logger.exception("haru drop: sleep request failed")

    def _remote_backend(self):
        """``(client module, session path, abandon coroutine fn)`` for the live path."""
        session = getattr(self, "_voice_session", None)
        if session is not None and getattr(session, "path", None) == "haru":
            from . import haru_client
            return haru_client, "haru", self._abandon_dead_haru
        from . import pipecat_client
        return pipecat_client, "pipecat", self._abandon_dead_pipecat

    async def _pump_pipecat_playback(self) -> None:
        try:
            await self._pump_pipecat_playback_loop()
        finally:
            # Issue #221: a reply still open when the pump stops (stream
            # stop, sleep, cancel) is closed here, never left without "done".
            reply_audio_meter.METER.close("pump_stopped")

    async def _pump_pipecat_playback_loop(self) -> None:
        try:
            pipecat_client, remote_path, abandon = self._remote_backend()
            client = pipecat_client.get_client()
        except Exception:
            return
        # Per-chat drop budget: each reconnect resets the client's own
        # attempt count, so without this a session that keeps dying
        # reconnects forever and the robot never sleeps or re-arms wake.
        drops = 0
        max_drops = _pipecat_max_drops_per_chat()
        while self._running:
            session = getattr(self, "_voice_session", None)
            if session is None or getattr(session, "path", None) != remote_path:
                break
            failure = getattr(client, "failure", None)
            self._touch_voice_path(force=failure != getattr(self, "_reported_pipe_failure", None))
            self._reported_pipe_failure = failure
            if not client.ready:
                if getattr(client, "_closed", False):
                    logger.info(
                        "pipecat client: local close before wait_until_ready; "
                        "pump stopping without reconnect or sleep"
                    )
                    break
                try:
                    ready = await pipecat_client.wait_until_ready()
                except Exception:
                    ready = False
                if ready:
                    continue
                if getattr(client, "_closed", False):
                    logger.info(
                        "pipecat client: local close during wait_until_ready; "
                        "pump stopping without reconnect or sleep"
                    )
                    break
                drops += 1
                _obs_bump("chat_drops")
                if drops > max_drops:
                    logger.error(
                        "pipecat client: drop %s this chat exceeds max %s; "
                        "giving up and sleeping",
                        drops, max_drops,
                    )
                    await abandon(f"{remote_path} connection keeps dropping")
                    break
                recovered = False
                reconnect = getattr(client, "reconnect_after_drop", None)
                if callable(reconnect):
                    try:
                        recovered = bool(await reconnect())
                    except Exception:
                        logger.exception("pipecat reconnect after drop failed")
                        recovered = False
                if recovered:
                    _obs_bump("chat_reconnects")
                    logger.error(
                        "pipecat client: reconnected after drop (%s/%s this chat)",
                        drops, max_drops,
                    )
                    continue
                await abandon(f"{remote_path} connection dropped")
                break
            item = await client.take_remote_pcm(timeout=0.1)
            if item is None:
                reply_audio_meter.METER.poll()
                continue
            sr, pcm = item
            audible = _pcm16_audible(pcm)
            if not self._admit_pipecat_frame(pcm, now=time.monotonic(), audible=audible):
                reply_audio_meter.METER.poll()
                continue
            if audible:
                reply_audio_meter.METER.received(len(pcm) // 2, int(sr or 48000))
            await self._queue_pipecat_playback(pcm, sr, gen=self._turn_gen)

    # The Pipecat track streams digital silence at 50 fps between replies.
    # Keep up to this much silence after the last audible frame (pauses
    # inside a reply); drop the rest so idle silence is not played, metered
    # as a reply, or treated as speaking (which blocked the nap).
    PIPECAT_SILENCE_TAIL_S = 0.6

    def _admit_pipecat_frame(
        self, pcm: bytes, *, now: float, audible: Optional[bool] = None,
    ) -> bool:
        if audible is None:
            audible = _pcm16_audible(pcm)
        if audible:
            self._pipecat_last_audible = now
            return True
        last = getattr(self, "_pipecat_last_audible", None)
        return last is not None and (now - last) < self.PIPECAT_SILENCE_TAIL_S

    def _start_pipecat_pump(self) -> None:
        task = getattr(self, "_pipecat_pump_task", None)
        if task is not None and not task.done():
            return
        try:
            self._pipecat_pump_task = asyncio.get_running_loop().create_task(
                self._pump_pipecat_playback(), name="pipecat-playback",
            )
        except RuntimeError:
            self._pipecat_pump_task = None

    async def _prime_voice_mode(self) -> None:
        try:
            from . import voice_mode as _vm
            # Wake-word map wins at each new conversation over set_voice_mode.
            _vm.clear_session_override()
        except Exception:
            pass
        self._voice_fallback_spoken = False
        self._prime_voice_session()
        session = self._voice_session
        if session is None:
            return
        if session.path == "pipecat":
            try:
                from . import pipecat_client
                from . import voice_mode
                from .pipecat_tools import LocalPipelineToolHost
                # Issue #269: the server LLM gets Reachy's persona + tools and
                # its calls run through this handler's registry dispatch.
                pipecat_client.set_tool_host(LocalPipelineToolHost(self))
                if session.mode == voice_mode.MODE_AUTO:
                    await pipecat_client.start_for_conversation(auto=True)
                else:
                    await pipecat_client.start_for_conversation()
                ready = await pipecat_client.wait_until_ready()
                if not ready:
                    if session.mode == voice_mode.MODE_AUTO:
                        error = pipecat_client.get_client().failure or "timeout"
                        await pipecat_client.stop_for_conversation()
                    else:
                        error = "timeout"
                    self._voice_session = voice_mode.unavailable_pipecat_session(
                        "pipecat start did not become ready", mode=session.mode, pipeline_error=error,
                    )
                    await self._speak_voice_fallback_once()
                else:
                    self._touch_voice_path(force=True)
                    self._start_pipecat_pump()
            except Exception:
                from . import voice_mode
                logger.exception("pipecat start failed")
                if session.mode == voice_mode.MODE_AUTO:
                    await pipecat_client.stop_for_conversation()
                self._voice_session = voice_mode.unavailable_pipecat_session(
                    "pipecat start failed", mode=session.mode, pipeline_error="signaling",
                )
                await self._speak_voice_fallback_once()
            return
        if session.path == "haru":
            from . import haru_client
            from . import voice_mode
            try:
                await haru_client.start_for_conversation()
                ready = await haru_client.wait_until_ready()
            except Exception:
                logger.exception("haru start failed")
                ready = False
            if not ready:
                err = ""
                try:
                    err = haru_client.get_client().last_error or ""
                except Exception:
                    pass
                self._voice_session = voice_mode.unavailable_haru_session(
                    f"haru start did not become ready ({err or 'no reply'})",
                )
            else:
                self._touch_voice_path(force=True)
                self._start_pipecat_pump()
            return
        self._touch_voice_path(force=True)
        if session.speak:
            await self._speak_voice_fallback_once()

    async def _process_turn(self, audio_bytes: bytes) -> None:
        """Process one speech turn: STT -> LLM -> Streaming TTS."""
        self._touch_voice_path()
        gen = self._turn_gen
        if getattr(self, "_turn_lat", None) is None:
            self._begin_turn_latency()
        try:
            session = getattr(self, "_voice_session", None)
            if session is not None and session.fail_closed:
                line = session.speak or ""
                if line:
                    await self._speak_unavailable_line(line)
                return
            if session is not None and getattr(session, "path", None) in (
                "pipecat", "pipecat_unavailable", "haru", "haru_unavailable",
            ):
                return
            if session is not None and session.speak:
                await self._speak_voice_fallback_once()
            if session is not None and session.path == "diarize":
                from . import diarizer
                from . import voice_mode
                wav_bytes = self._pcm_to_wav(audio_bytes, sample_rate=16000)
                try:
                    result = await diarizer.get_diarizer().diarize_wav(wav_bytes)
                except diarizer.DiarizerUnavailable:
                    await self._speak_unavailable_line(voice_mode.DIARIZE_UNAVAILABLE_LINE)
                    return
                transcript = (result.text_for_llm or "").strip()
                if not transcript:
                    logger.info("Local pipeline: diarizer returned empty; skipping turn")
                    self._stop_think_cue("noise")
                    return
                self._turn_transcribed = True
                await self._respond_to_transcript(transcript, _wrapped=True)
                return
            wav_bytes = self._pcm_to_wav(audio_bytes, sample_rate=16000)
            transcript = await self._transcribe_audio(wav_bytes, gen=gen)
            if not self._is_current_gen(gen):
                return
            if not transcript or not transcript.strip():
                logger.info(
                    "Local pipeline: STT returned empty transcript (%.2fs audio); skipping turn",
                    len(audio_bytes) / 32000.0,
                )
                self._stop_think_cue("noise")
                return
            if is_noise_or_filler_transcript(transcript):
                logger.info(
                    "Local pipeline: STT noise/filler (chars=%d); skipping turn",
                    len(transcript.strip()),
                )
                self._stop_think_cue("noise")
                return

            self._turn_transcribed = True
            await self._respond_to_transcript(transcript, _wrapped=True)
        except asyncio.CancelledError:
            self._stop_think_cue("cancel")
            logger.debug("Local pipeline: turn processing cancelled.")
            raise
        except Exception as e:
            self._stop_think_cue("error")
            logger.error("Local pipeline turn processing error: %s", e, exc_info=True)
            await self.output_queue.put(
                AdditionalOutputs({"role": "assistant", "content": f"[Error: {e}]"})
            )

    async def _respond_to_transcript(self, transcript: str, _wrapped: bool = False) -> None:
        """Log + record the user's words, then LLM -> streaming TTS."""
        try:
            transcript = transcript.strip()
            if is_noise_or_filler_transcript(transcript):
                logger.info(
                    "Local pipeline: dropped noise/filler transcript (chars=%d)",
                    len(transcript),
                )
                self._stop_think_cue("noise")
                return
            try:
                from . import live_diarize
                if live_diarize.diarize_enabled():
                    labeled, dmeta = live_diarize.label_user_turn(transcript)
                    logger.info(
                        "Local pipeline diarize: used=%s speaker=%s "
                        "age_ms=%s moss_chars=%d",
                        int(bool(dmeta.get("used"))),
                        dmeta.get("speaker_id") if dmeta.get("speaker_id") is not None else "-",
                        dmeta.get("age_ms") if dmeta.get("age_ms") is not None else "-",
                        len(transcript),
                    )
                    if self._turn_lat is not None:
                        self._turn_lat.note_diarize(
                            dmeta.get("speaker_id"), dmeta.get("age_ms"))
                    if dmeta.get("used") and labeled:
                        transcript = labeled
            except Exception:
                logger.debug("live diarize label attach failed", exc_info=True)
            logger.info("Local pipeline user transcript chars=%d", len(transcript))
            self._arm_think_cue()

            mark_conversation_activity()
            try:
                from reachy_subconscious_expression_app.guardian.orchestrator import (
                    note_user_engagement,
                )
                note_user_engagement("chat")
            except Exception:
                logger.debug("note_user_engagement after transcript failed",
                             exc_info=True)
            try:
                from reachy_subconscious_expression_app.expression.anim_handoff import (
                    mark_user_turn,
                )
                mark_user_turn()
            except Exception:
                logger.debug("mark_user_turn after transcript failed",
                             exc_info=True)
            await self.output_queue.put(AdditionalOutputs({"role": "user", "content": transcript}))
            self.conversation_history.append({"role": "user", "content": transcript})

            await self._run_llm_and_tts(transcript)
        except asyncio.CancelledError:
            self._stop_think_cue("cancel")
            if not _wrapped:
                logger.debug("Local pipeline: turn processing cancelled.")
            raise
        except Exception as e:
            self._stop_think_cue("error")
            if _wrapped:
                raise
            logger.error("Local pipeline turn processing error: %s", e, exc_info=True)
            await self.output_queue.put(
                AdditionalOutputs({"role": "assistant", "content": f"[Error: {e}]"})
            )

    @staticmethod
    def _pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000, num_channels: int = 1, sampwidth: int = 2) -> bytes:
        """Encode raw PCM bytes into WAV bytes."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(num_channels)
            wf.setsampwidth(sampwidth)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_data)
        return buf.getvalue()

    async def _transcribe_audio(self, wav_bytes: bytes, gen: Optional[int] = None,
                                is_current: Optional[Callable[[], bool]] = None) -> str:
        """Transcribe one utterance per ``LOCAL_STT_MODE``.

        ``auto`` (default): remote primary first (split connect/read
        timeout), then the Whisper fallback URL. On-board tiny.en is not
        in the live chat chain. ``onboard``: never touch the network.
        ``remote``: HTTP only.

        Leading/trailing silence is trimmed (issue #121) before any backend
        sees the clip. An all-silent clip returns empty text and skips STT.
        """
        trimmed = remote_stt.trim_silence_wav(wav_bytes)
        if not trimmed:
            logger.info("Local pipeline STT: silent clip — skipped")
            return ""
        wav_bytes = trimmed
        mode = onboard_stt.stt_mode()
        backend = "none"
        result = ""
        t0 = time.monotonic()
        if mode == "onboard":
            text = await self._transcribe_onboard(
                wav_bytes, gen=gen, is_current=is_current)
            backend = "onboard"
            result = text or ""
        else:
            result = await self._transcribe_remote(wav_bytes)
            backend = getattr(self, "_last_stt_backend", None) or "primary"
        result = remote_stt.polish_transcript(result or "")
        elapsed = time.monotonic() - t0
        label = remote_stt.backend_label(backend)
        logger.info(
            "Local pipeline STT: backend=%s label=%s elapsed=%.2fs chars=%d",
            backend, label, elapsed, len(result),
        )
        if self._turn_lat is not None:
            self._turn_lat.mark_stt(
                backend, speakers=remote_stt.speaker_count(result))
        return result

    async def _transcribe_onboard(self, wav_bytes: bytes, gen: Optional[int] = None,
                                  is_current: Optional[Callable[[], bool]] = None) -> Optional[str]:
        """On-board STT; None when unavailable/failed (caller may fall back).

        Issue #56 (C7): the worker thread cannot be cancelled, so the model
        serialises transcriptions (one at a time on the Pi's 4 cores) and an
        utterance superseded by a barge-in while it waits is skipped."""
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                rate = wf.getframerate()
                pcm = wf.readframes(wf.getnframes())
            return await asyncio.to_thread(
                onboard_stt.shared().transcribe_pcm16, pcm, rate,
                is_current=is_current or (lambda: self._is_current_gen(gen)))
        except Exception as e:
            logger.warning("On-board STT failed: %s", e, exc_info=True)
            return None

    async def _transcribe_remote(self, wav_bytes: bytes) -> str:
        """Single-flight remote STT: a newer barge-in drops the older POST."""
        self._stt_flight_seq += 1
        seq = self._stt_flight_seq
        prev = self._stt_flight_task
        if prev is not None and not prev.done():
            prev.cancel()
            try:
                await prev
            except (asyncio.CancelledError, Exception):
                pass
        task = asyncio.create_task(self._transcribe_remote_http(wav_bytes))
        self._stt_flight_task = task
        try:
            text = await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            if seq != self._stt_flight_seq:
                return ""
            raise
        if seq != self._stt_flight_seq:
            return ""
        return text

    async def _transcribe_remote_http(self, wav_bytes: bytes) -> str:
        """Transcribe WAV via primary then fallback LAN STT.

        Primary uses a split httpx timeout (short connect, long read) so a
        connected MOSS request is not cut at 2 s. Fallback only after a
        connect error or a real read timeout — never while the primary
        request is still in flight. Fallback models share one deadline.
        Transcript polish is applied once by ``_transcribe_audio``.
        """
        self._last_stt_backend = "primary"
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0)
            )

        headers = remote_stt.lan_stt_headers()
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        stt_posts: list[tuple[str, str, dict]] = []
        if self._stt_url:
            stt_posts.append(
                (self._stt_url, remote_stt.remote_model(), headers)
            )
        elif not (
            os.environ.get("LOCAL_STT_URL")
            or os.environ.get("LOCAL_STT_PRIMARY")
        ):
            logger.info("LOCAL_STT_URL not configured; skip remote primary STT")
        try:
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import is_proxy_url, proxy_key, stt_targets
            scoped = stt_targets()
            if scoped:
                stt_posts = []
                key = proxy_key()
                for t in scoped:
                    h = headers
                    # Proxy key only for the proxy host; other STT keeps
                    # its existing headers.
                    if key and is_proxy_url(t.url):
                        h = dict(headers)
                        h["Authorization"] = f"Bearer {key}"
                    stt_posts.append((t.url, t.model, h))
            elif scope_now() == "lan":
                from ..core.processing_scope import allows_url
                if not allows_url("stt", self._stt_url):
                    stt_posts = []
        except Exception:
            pass

        # 1. Primary STT (proxy first in lan when configured)
        for stt_url, stt_model, stt_headers in stt_posts:
            try:
                resp = await self._http_client.post(
                    stt_url, headers=stt_headers, files=files,
                    data={"model": stt_model},
                    timeout=remote_stt.primary_httpx_timeout(),
                )
                if resp.status_code == 200:
                    text = resp.json().get("text", "") or ""
                    if text:
                        self._last_stt_backend = "primary"
                        return text
                else:
                    logger.warning(
                        "Primary STT returned HTTP %d: %s",
                        resp.status_code,
                        resp.text[:120],
                    )
            except asyncio.CancelledError:
                raise
            except (httpx.ConnectError, httpx.ReadTimeout) as e:
                logger.warning(
                    "Primary STT failed (%s); attempting fallback",
                    type(e).__name__,
                )
            except Exception as e:
                logger.warning(
                    "Primary STT failed (%s); attempting fallback",
                    type(e).__name__,
                )

        # 2. Fallback STT — one shared deadline across models. A timeout or
        # connect error skips the rest so a dead box cannot burn 5s+5s.
        # LAN/device must not follow a cloud fallback URL.
        use_fallback = True
        try:
            from ..core.processing_scope import allows_url
            use_fallback = allows_url("stt", self._stt_fallback_url)
        except Exception:
            use_fallback = True
        if use_fallback and self._stt_fallback_url:
            fallback_budget = remote_stt.fallback_timeout_s()
            deadline = time.monotonic() + fallback_budget
            try:
                for model_name in remote_stt.fallback_models():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        resp = await self._http_client.post(
                            self._stt_fallback_url,
                            headers=headers,
                            files=files,
                            data={"model": model_name},
                            timeout=remote_stt.fallback_httpx_timeout(remaining),
                        )
                        if resp.status_code == 200:
                            text = resp.json().get("text", "") or ""
                            if text:
                                self._last_stt_backend = "fallback"
                                return text
                    except asyncio.CancelledError:
                        raise
                    except (httpx.TimeoutException, httpx.ConnectError):
                        logger.warning(
                            "Fallback STT %s failed (%s); skipping remaining models",
                            model_name,
                            "timeout/connect",
                        )
                        break
                    except Exception:
                        continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.error("Fallback STT failed (%s)", type(e).__name__)

        try:
            from ..core.processing_scope import current as scope_now
            if scope_now() == "lan":
                text = await self._transcribe_onboard(wav_bytes)
                if text:
                    self._last_stt_backend = "onboard"
                    return text
        except Exception:
            logger.warning("LAN onboard STT fallback failed", exc_info=True)

        return ""

    def _get_instructions(self) -> str:
        """Reachy persona + embodiment + tools; never the vendor generic script."""
        text = ""
        try:
            from .reachy_prompt import ensure_reachy_contract, install as install_reachy
            try:
                install_reachy()
            except Exception:
                pass
            from reachy_mini_conversation_app.prompts import get_session_instructions
            instructions = get_session_instructions()
            if instructions and isinstance(instructions, str):
                text = instructions
            text = ensure_reachy_contract(text)
        except BaseException as e:
            logger.warning(
                "Could not load session instructions (%s); using Reachy default", e)
            try:
                from .reachy_prompt import session_instructions
                text = session_instructions()
            except Exception:
                text = (
                    "You are Reachy, a physical robot in this room. "
                    "When asked to sleep, rest, or power down, call go_to_sleep."
                )
        if not text:
            from .reachy_prompt import session_instructions
            text = session_instructions()
        if "## SPEAKER TAGS" not in text:
            text = f"{text.rstrip()}\n\n{remote_stt.SPEAKER_TAG_GUIDANCE}\n"
        return text

    def _llm_max_tokens(self) -> int:
        try:
            n = int(os.environ.get("LOCAL_LLM_MAX_TOKENS", "192"))
        except ValueError:
            n = 192
        return max(32, min(n, 512))

    def _llm_history(self) -> int:
        try:
            n = int(os.environ.get("LOCAL_LLM_HISTORY", "10"))
        except ValueError:
            n = 10
        return max(0, min(n, 40))

    def _llm_enable_thinking(self) -> bool:
        raw = (os.environ.get("LOCAL_LLM_ENABLE_THINKING") or "").strip().lower()
        return raw in ("1", "true", "yes", "on")

    def _llm_request_payload(
        self,
        user_text: str,
        model: Optional[str] = None,
        *,
        min_history: int = 0,
        tool_choice: Optional[str] = None,
        destination: Optional[str] = None,
    ) -> dict:
        """Streaming chat payload: capped tokens, bounded history, no thinking."""
        del user_text  # history already holds the latest user turn
        dest = destination
        if dest is None:
            try:
                from ..core.processing_scope import chat_targets
                targets = chat_targets()
                dest = targets[0].destination if targets else None
            except Exception:
                dest = None
        if dest == "device":
            try:
                from ..core.processing_scope import (
                    device_max_tokens,
                    device_system_prompt,
                    filter_chat_tools,
                )
                instructions = device_system_prompt()
                max_tokens = device_max_tokens()
                tools = filter_chat_tools(
                    installed_chat_tools(speaker_notes=False),
                    destination="device",
                )
            except Exception:
                instructions = self._get_instructions()
                max_tokens = self._llm_max_tokens()
                tools = installed_chat_tools()
        else:
            instructions = self._get_instructions()
            max_tokens = self._llm_max_tokens()
            tools = installed_chat_tools()
            try:
                from ..conscious.conv_tool_index import apply_tool_index, log_prompt_budget
                tools, instructions, meta = apply_tool_index(
                    tools, instructions, destination=dest,
                )
                log_prompt_budget(
                    logger,
                    destination=dest,
                    enabled=bool(meta.get("enabled")),
                    tools=tools,
                    instructions=instructions,
                    index_text=str(meta.get("index_text") or ""),
                )
            except Exception:
                logger.debug("tool index apply failed; using full native tools",
                             exc_info=True)
        self._last_chat_dest = dest
        if dest == "device":
            try:
                from ..conscious.conv_tool_index import log_prompt_budget
                log_prompt_budget(
                    logger,
                    destination=dest,
                    enabled=False,
                    tools=tools,
                    instructions=instructions,
                )
            except Exception:
                pass
        tools, instructions, volatile = self._stabilize_prompt_prefix(
            dest, tools, instructions,
        )
        messages = [{"role": "system", "content": instructions}]
        hist = max(self._llm_history(), max(0, int(min_history)))
        if dest == "device":
            hist = min(hist, 4)
        if hist:
            messages.extend(self.conversation_history[-hist:])
        from .prompt_prefix import attach_volatile_to_last_user
        messages = attach_volatile_to_last_user(messages, volatile)
        model_id = model or self._llm_model
        # Tools before messages so llama.cpp's prompt-cache prefix
        # (tools + system) stays byte-stable while history grows.
        payload: dict[str, Any] = {"model": model_id}
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = tool_choice or "auto"
        payload["messages"] = messages
        payload["stream"] = True
        payload["max_tokens"] = max_tokens
        payload["stream_options"] = {"include_usage": True}
        # Qwen3 thinking can burn 10+s before the first audible token.
        # Device sends top-level llama-server fields via no_think_fields.
        if dest != "device" and (
            not self._llm_enable_thinking()
            and "qwen" in (model_id or "").lower()
        ):
            payload["extra_body"] = {
                "enable_thinking": False,
                "chat_template_kwargs": {"enable_thinking": False},
            }
        try:
            from ..core.processing_scope import no_think_fields
            payload.update(no_think_fields(dest))
        except Exception:
            pass
        return payload

    def _stabilize_prompt_prefix(
        self,
        dest: Optional[str],
        tools: list,
        instructions: str,
    ) -> tuple[list, str, str]:
        """Drop per-turn clock/notes from the system prompt; keep tools stable."""
        from .prompt_prefix import split_stable_and_volatile
        del dest  # destination only selects the builder above
        stable, volatile = split_stable_and_volatile(instructions)
        locked = list(tools or [])

        def _name(item: Any) -> str:
            fn = item.get("function") if isinstance(item, dict) else None
            if isinstance(fn, dict) and fn.get("name"):
                return str(fn["name"])
            return str((item or {}).get("name") or "") if isinstance(item, dict) else ""

        names = [_name(t) for t in locked]
        # Hybrid ads keep run_tool / hot / lookup order. Full catalogs sort
        # so a registry reshuffle cannot bust the llama.cpp prefix.
        if "run_tool" not in names:
            locked.sort(key=_name)
        return locked, stable, volatile

    async def _wrap_coroutine_safe(self, coro) -> None:
        """Wrap an async coroutine with error logging and output queue error delivery."""
        try:
            await coro
        except asyncio.CancelledError:
            logger.debug("Local pipeline: turn cancelled.")
            raise
        except Exception as e:
            logger.error("Local pipeline turn error: %s", e, exc_info=True)
            await self.output_queue.put(
                AdditionalOutputs({"role": "assistant", "content": f"[Error: {e}]"})
            )

    async def _safe_run_llm_and_tts(self, text: str) -> None:
        """Run LLM and TTS pipeline with error handling for background tasks."""
        await self._wrap_coroutine_safe(self._run_llm_and_tts(text))

    async def _finish_tts_worker(
        self,
        sentence_queue: asyncio.Queue,
        tts_task: asyncio.Task,
    ) -> None:
        """Unblock the TTS worker started for this turn."""
        if tts_task.done():
            return
        try:
            sentence_queue.put_nowait(None)
        except Exception:
            tts_task.cancel()
        try:
            await tts_task
        except asyncio.CancelledError:
            raise
        except Exception:
            pass

    async def _speak_chat_unavailable(self) -> None:
        """Play the existing chat-unavailable line (or drop the turn)."""
        line = None
        try:
            from ..core.processing_scope import consume_unavailable_line
            line = consume_unavailable_line("chat_llm")
        except Exception:
            line = None
        if not line:
            try:
                from ..core.processing_scope import chat_unavailable_line
                line = chat_unavailable_line()
            except Exception:
                line = "I can't chat right now."
        if line:
            await self._stream_tts_sentence(line)
            await self._wait_for_queued_playback()

    def _tool_destination(self) -> Optional[str]:
        dest = getattr(self, "_last_chat_dest", None)
        if dest:
            return dest
        try:
            from ..core.processing_scope import current as scope_now
            return scope_now()
        except Exception:
            return None

    async def _dispatch_registry_tool(self, name: str, arguments: str) -> str:
        """Run one registry tool and return a JSON string for ``role: tool``."""
        try:
            args = json.loads(arguments or "{}")
            if not isinstance(args, dict):
                args = {}
        except Exception:
            args = {}
        dest = self._tool_destination()
        if name in ("run_tool", "lookup_tool"):
            try:
                from ..conscious.conv_tool_index import (
                    LOOKUP_TOOL_NAME,
                    RUN_TOOL_NAME,
                    dispatch_run_tool,
                    lookup_tool_result,
                )
            except ImportError:
                return json.dumps({"ok": False, "error": "tool index unavailable"})
            try:
                if name == RUN_TOOL_NAME:
                    result = await dispatch_run_tool(
                        self.deps,
                        args.get("name"),
                        args.get("args") if "args" in args else {},
                        destination=dest,
                    )
                    return json.dumps(result)
                if name == LOOKUP_TOOL_NAME:
                    return json.dumps(
                        lookup_tool_result(args.get("name"), destination=dest)
                    )
            except Exception as exc:
                logger.exception("hybrid tool dispatch failed")
                return json.dumps({"ok": False, "error": type(exc).__name__})
        tool = None
        try:
            from reachy_mini_conversation_app.tools import core_tools as core
            tool = (getattr(core, "ALL_TOOLS", None) or {}).get(name)
        except Exception:
            tool = None
        if tool is None:
            return json.dumps({"ok": False, "error": f"unknown tool {name}"})
        try:
            result = tool(self.deps, **args)
            if inspect.isawaitable(result):
                result = await result
        except Exception as e:
            logger.exception("chat tool %s failed", name)
            return json.dumps({"ok": False, "error": type(e).__name__})
        if isinstance(result, str):
            return result
        try:
            return json.dumps(result)
        except Exception:
            return json.dumps({"ok": False, "error": "unserializable tool result"})

    async def _apply_tool_calls(self, calls: list[dict]) -> list[str]:
        """Dispatch assembled calls via the registry and append tool messages."""
        assistant_tc = [{
            "id": c["id"],
            "type": "function",
            "function": {"name": c["name"], "arguments": c["arguments"]},
        } for c in calls]
        self.conversation_history.append({
            "role": "assistant",
            "content": None,
            "tool_calls": assistant_tc,
        })
        results: list[str] = []
        for c in calls:
            logger.info(
                "chat tool dispatch name=%s args=%s",
                c.get("name"),
                redact_tool_args(c.get("arguments") or ""),
            )
            content = await self._dispatch_registry_tool(c["name"], c["arguments"])
            results.append(content)
            self.conversation_history.append({
                "role": "tool",
                "tool_call_id": c["id"],
                "content": content,
            })
        return results

    async def _after_text_reply(
        self,
        user_text: str,
        assistant_tokens: list[str],
        *,
        dest,
        post_url,
        llm_headers,
        model,
        end_llm_wait,
    ) -> bool:
        """Off-task guard, then sleep-intent fallback.

        Returns True when the judged text still needs to be enqueued
        (held JSON / retry / sleep line). Ordinary replies already
        streamed live and return False.
        """
        from .off_task_reply import (
            NEUTRAL_LINE,
            OFF_TASK_RETRY_NOTE,
            is_off_task_reply,
        )

        replaced = False
        reply = "".join(assistant_tokens).strip()
        # Empty after a JSON-strip (#182) is the same as an off-task blob.
        if is_off_task_reply(reply) or not reply:
            assistant_tokens.clear()
            replaced = True
            try:
                retry = self._llm_request_payload(
                    user_text, model=model, destination=dest,
                    tool_choice="none",
                )
                msgs = list(retry.get("messages") or [])
                msgs.append({"role": "system", "content": OFF_TASK_RETRY_NOTE})
                retry["messages"] = msgs
                from ..core.processing_scope import device_chat_slot
                with device_chat_slot(dest):
                    async with self._http_client.stream(
                        "POST", post_url, headers=llm_headers, json=retry,
                        timeout=llm_httpx_timeout(),
                    ) as response:
                        if response.status_code == 200:
                            await self._consume_chat_sse(
                                response, SentenceChunker(),
                                asyncio.Queue(), assistant_tokens,
                                end_llm_wait, apply_tools=False,
                                enqueue=False,
                            )
            except Exception:
                logger.warning("off-task reply retry failed; fail closed",
                               exc_info=True)
            reply = "".join(assistant_tokens).strip()
            if is_off_task_reply(reply) or not reply:
                assistant_tokens.clear()
                assistant_tokens.append(NEUTRAL_LINE)
                logger.warning(
                    "off-task reply guard: speaking explicit fallback %r",
                    NEUTRAL_LINE,
                )
        slept = await self._maybe_sleep_intent(
            user_text, dest=dest, post_url=post_url,
            llm_headers=llm_headers, model=model,
            already_sleep=False,
        )
        if slept:
            from .off_task_reply import NEUTRAL_LINE as _neutral
            now = "".join(assistant_tokens).strip()
            if (not now) or now == _neutral or is_off_task_reply(now):
                assistant_tokens.clear()
                assistant_tokens.append(FALLBACK_SLEEP_LINE)
                replaced = True
        return replaced

    async def _maybe_sleep_intent(
        self,
        user_text: str,
        *,
        dest,
        post_url,
        llm_headers,
        model,
        already_sleep: bool = False,
    ) -> bool:
        """Classify sleep with a tiny LAN/device call; write the guardian verb.

        Opt-in (``REACHY_SLEEP_INTENT_CLASSIFIER``). Skipped when a sleep
        tool already ran this turn. Uses the device chat slot when dest
        is device so we do not race the on-robot llama-server.
        """
        if already_sleep:
            return False
        try:
            from .sleep_intent import (
                classify_request_payload,
                may_classify,
                trigger_guardian_sleep,
                verdict_from_chat_response,
            )
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import device_chat_slot
            scope = scope_now()
            if not may_classify(scope=scope, destination=dest):
                return False
            body = classify_request_payload(user_text, model or self._llm_model)
            with device_chat_slot(dest):
                resp = await self._http_client.post(
                    post_url, headers=llm_headers, json=body, timeout=8.0,
                )
            if getattr(resp, "status_code", 0) != 200:
                return False
            yes = verdict_from_chat_response(resp.json())
            if yes is True:
                return bool(trigger_guardian_sleep(reason="classified sleep intent"))
            return False
        except Exception:
            logger.info("sleep intent classify failed; fail closed")
            return False

    async def _consume_chat_sse(
        self,
        response,
        chunker: SentenceChunker,
        sentence_queue: asyncio.Queue,
        assistant_tokens: list[str],
        end_llm_wait,
        *,
        apply_tools: bool,
        first_content_s: float | None = None,
        stream_deadline_s: float | None = None,
        followup: bool = False,
        enqueue: bool = True,
    ) -> list[dict]:
        """Read one SSE chat stream. Feed content to TTS; assemble tool_calls.

        Wall-clock deadlines (issue #153) use ``time.monotonic()``. Keep-alive
        comments (``:``), empty frames, and reasoning-only deltas do not
        reset them. On deadline or cancel the HTTP stream is aclosed.
        One structured log line is emitted; it never includes message text.
        """
        if first_content_s is None:
            first_limit = llm_followup_deadline_s() if followup else llm_first_content_s()
        else:
            first_limit = float(first_content_s)
        if stream_deadline_s is None:
            overall_limit = llm_followup_deadline_s() if followup else llm_stream_deadline_s()
        else:
            overall_limit = float(stream_deadline_s)

        tool_acc: dict = {}
        stream_san = getattr(self, "_llm_stream_sanitizer", None)
        if stream_san is None:
            stream_san = SpeechTextSanitizer()
            self._llm_stream_sanitizer = stream_san
        started = time.monotonic()
        t_first_frame: float | None = None
        t_first_content: float | None = None
        chunks = 0
        nbytes = 0
        keepalives = 0
        saw_reasoning = False
        got_content = False
        finish_reason = "none"
        fired: str | None = None
        cancelled = False
        held_sentences: list[str] = []
        released_speech = False

        async def _offer_sentence(sentence: str) -> None:
            """Stream live once the first sentence is speakable.

            JSON / off-task first sentences stay off the TTS queue so the
            reply guard can retry without a full-reply TTS delay on
            ordinary turns.
            """
            nonlocal released_speech
            if not enqueue or not sentence:
                return
            if released_speech:
                await sentence_queue.put(sentence)
                return
            held_sentences.append(sentence)
            probe = "".join(held_sentences).strip()
            try:
                from .off_task_reply import should_hold_speech
                hold = should_hold_speech(probe)
            except Exception:
                hold = False
            if hold:
                return
            for item in held_sentences:
                await sentence_queue.put(item)
            held_sentences.clear()
            released_speech = True

        def _deadline_which(now: float) -> str | None:
            if not got_content and now >= started + first_limit:
                return "followup" if followup else "first_content"
            if now >= started + overall_limit:
                return "followup" if followup else "stream"
            return None

        def _remain(now: float) -> float:
            overall = started + overall_limit
            if not got_content:
                return min(started + first_limit, overall) - now
            return overall - now

        async def _note_content() -> None:
            nonlocal got_content, t_first_content
            if t_first_content is None:
                t_first_content = time.monotonic() - started
            got_content = True
            end_llm_wait()
            if self._turn_lat is not None:
                self._turn_lat.mark_llm_ttft()

        try:
            lines = response.aiter_lines()
            while True:
                now = time.monotonic()
                which = _deadline_which(now)
                if which:
                    fired = which
                    await aclose_sse(response)
                    break
                try:
                    line = await asyncio.wait_for(
                        anext(lines), timeout=max(_remain(now), 0.001),
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    fired = _deadline_which(time.monotonic()) or (
                        "followup" if followup else (
                            "first_content" if not got_content else "stream"
                        )
                    )
                    await aclose_sse(response)
                    break

                if isinstance(line, bytes):
                    nbytes += len(line)
                    line = line.decode("utf-8", "replace")
                else:
                    nbytes += len(str(line).encode("utf-8", "replace"))
                if t_first_frame is None:
                    t_first_frame = time.monotonic() - started
                    if self._turn_lat is not None:
                        self._turn_lat.mark_llm_headers()
                        mid = _header_get(response, "x-litellm-model-id")
                        if mid:
                            self._turn_lat.llm_model_id = mid
                    remaining = _header_get(
                        response, "x-ratelimit-remaining-tokens")
                    retry_after = _header_get(response, "retry-after")
                    if remaining or retry_after:
                        logger.info(
                            "Local pipeline LLM ratelimit remaining_tokens=%s "
                            "retry_after=%s",
                            remaining or "-",
                            retry_after or "-",
                        )

                if not line:
                    continue
                if line.startswith(":"):
                    keepalives += 1
                    continue
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if data_str == "[DONE]":
                    break
                chunks += 1
                try:
                    chunk_obj = json.loads(data_str)
                except Exception:
                    continue
                usage = chunk_obj.get("usage") or {}
                if usage and self._turn_lat is not None:
                    pt = usage.get("prompt_tokens")
                    ct = usage.get("completion_tokens")
                    if pt is not None:
                        self._turn_lat.prompt_tokens = int(pt)
                    if ct is not None:
                        self._turn_lat.completion_tokens = int(ct)
                choice = (chunk_obj.get("choices") or [{}])[0] or {}
                if choice.get("finish_reason"):
                    finish_reason = str(choice.get("finish_reason"))
                delta = choice.get("delta") or {}
                if delta.get("reasoning_content") or delta.get("reasoning"):
                    saw_reasoning = True
                if apply_tools:
                    tcs = delta.get("tool_calls")
                    if tcs:
                        merge_tool_call_delta(tool_acc, tcs)
                        await _note_content()
                text = delta.get("content") or ""
                if not text:
                    continue
                await _note_content()
                # Root leak: memory / de-dup tool JSON (is_duplicate, uuid,
                # summary, …) must never enter the reply stream. The
                # sanitizer also drops leftover blobs as a backstop.
                if looks_like_json_blob(text):
                    continue
                # Layer 1: strip markdown as tokens arrive, before history,
                # the web UI transcript, or sentence chunking. TTS still
                # sanitizes again at the speak choke (layer 2).
                text = stream_san.feed(text).text
                if not text or looks_like_json_blob(text):
                    continue
                assistant_tokens.append(text)
                for sentence in chunker.feed(text):
                    await _offer_sentence(sentence)
        except asyncio.CancelledError:
            cancelled = True
            await aclose_sse(response)
            raise
        finally:
            end_llm_wait()
            assembled = finished_tool_calls(tool_acc) if apply_tools else []
            if not cancelled:
                # A follow-up completion reuses this sanitizer. Hold carry
                # (open fence / unclosed **) so the next SSE can close it.
                if assembled:
                    stream_san.discard_open_tool_block()
                else:
                    leftover = stream_san.flush().text
                    if leftover and not looks_like_json_blob(leftover):
                        assistant_tokens.append(leftover)
                        for sentence in chunker.feed(leftover):
                            await sentence_queue.put(sentence)
                remaining = chunker.flush()
                if remaining:
                    await _offer_sentence(remaining)
                if enqueue and held_sentences and not released_speech:
                    probe = "".join(assistant_tokens).strip() or "".join(
                        held_sentences).strip()
                    try:
                        from .off_task_reply import is_off_task_reply
                        off = is_off_task_reply(probe)
                    except Exception:
                        off = False
                    if not off:
                        for item in held_sentences:
                            await sentence_queue.put(item)
                        held_sentences.clear()
                        released_speech = True
            if self._turn_lat is not None:
                self._turn_lat.mark_llm_total()
            pt = getattr(self._turn_lat, "prompt_tokens", None) if self._turn_lat else None
            ct = getattr(self._turn_lat, "completion_tokens", None) if self._turn_lat else None
            n_tools = 0
            if apply_tools:
                try:
                    n_tools = len(finished_tool_calls(tool_acc))
                except Exception:
                    n_tools = len(tool_acc)
            logger.info(
                "LLM stream chunks=%d bytes=%d keepalives=%d reasoning=%s "
                "t_first_frame=%s t_first_content=%s finish_reason=%s "
                "tool_calls=%d deadline=%s prompt_tokens=%s completion_tokens=%s",
                chunks,
                nbytes,
                keepalives,
                "yes" if saw_reasoning else "no",
                _fmt_sse_t(t_first_frame),
                _fmt_sse_t(t_first_content),
                finish_reason,
                n_tools,
                fired or "none",
                "-" if pt is None else str(pt),
                "-" if ct is None else str(ct),
            )
        if fired:
            raise LlmStreamDeadline(fired)
        return assembled if apply_tools else []

    async def _run_llm_and_tts(self, user_text: str) -> bool:
        """Stream chat completions from LLM, chunk into sentences, and stream TTS.

        Returns True when a model answered. Failed turns are not added to
        chat history (issue #161).
        """
        self._llm_stream_sanitizer = SpeechTextSanitizer()
        circ = get_circuit()
        if circ.is_open():
            if circ.consume_moment_line():
                await self._stream_tts_sentence(MOMENT_LINE)
                await self._wait_for_queued_playback()
            self._drop_failed_user_turn()
            return False
        if self._turn_lat is None:
            self._begin_turn_latency()
        self._turn_lat.preview = _preview_transcript(user_text)
        self._ensure_http_client()

        payload = self._llm_request_payload(user_text)

        gen = self._turn_gen
        sentence_queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        from .directive_echo import internal_directive
        tts_task = asyncio.create_task(self._tts_worker(
            sentence_queue, gen=gen, directive=internal_directive(user_text)))
        assistant_tokens: list[str] = []

        scope_label = "unknown"
        targets: list = []
        models_to_try: list[str] = []
        try:
            from ..core.processing_scope import (
                allows,
                chat_completions_url,
                chat_models,
                chat_targets,
                classify_url,
                current as scope_now,
                format_chat_targets,
            )
            scope_label = scope_now()
            targets = list(chat_targets())
            if not targets and scope_label == "cloud":
                dest = classify_url(self._llm_url) if self._llm_url else "cloud"
                if allows("chat_llm", dest):
                    for name in chat_models(self._llm_model, self._llm_fallback_model):
                        url = self._llm_url or chat_completions_url(self._llm_url)
                        if url:
                            from ..core.processing_scope import ServiceTarget
                            targets.append(ServiceTarget(
                                "chat_llm", dest, url, name,
                            ))
            models_to_try = [t.model for t in targets]
            logger.info(
                "Local pipeline: _run_llm_and_tts starting (chars=%d, "
                "targets=%s scope=%s)",
                len(user_text or ""),
                format_chat_targets(targets),
                scope_label,
            )
        except Exception:
            targets = []
            models_to_try = []
            try:
                from ..core.processing_scope import current as scope_now
                scope_label = scope_now()
            except Exception:
                scope_label = "unknown"
            if scope_label == "cloud":
                models_to_try = [self._llm_model]
                if (
                    self._llm_fallback_model
                    and self._llm_fallback_model != self._llm_model
                ):
                    models_to_try.append(self._llm_fallback_model)
                logger.exception(
                    "Local pipeline: chat_targets failed; cloud fallback "
                    "models=%s scope=%s",
                    models_to_try, scope_label,
                )
            else:
                logger.exception(
                    "Local pipeline: chat_targets failed; fail-closed "
                    "(send nothing) targets=[] scope=%s",
                    scope_label,
                )
            logger.info(
                "Local pipeline: _run_llm_and_tts starting (chars=%d, "
                "targets=[] scope=%s)",
                len(user_text or ""),
                scope_label,
            )
        if not models_to_try:
            await self._finish_tts_worker(sentence_queue, tts_task)
            await self._speak_chat_unavailable()
            self._drop_failed_user_turn()
            return False

        from ..conscious import conv_mode_tool as _mode_tool
        from ..core.cpu_budget import heavy_inference
        _llm_wait = heavy_inference("llm")
        _llm_wait.__enter__()  # until the first token (or the stream ends)
        _llm_wait_open = True
        _mode_tool.defer_mode_writes(True)

        def _end_llm_wait() -> None:
            nonlocal _llm_wait_open
            if _llm_wait_open:
                _llm_wait_open = False
                _llm_wait.__exit__(None, None, None)

        try:
            stream_succeeded = False
            follow_dest = None
            follow_url = None
            follow_headers: dict | None = None
            pending_tools: list[dict] = []
            first_deadline: LlmStreamDeadline | None = None
            last_http_retry: _LlmHttpRetry | None = None
            payload: dict = {}
            chunker = SentenceChunker()
            pair_list = list(targets) if targets else [
                type("T", (), {"model": m, "url": self._llm_url, "destination": "cloud"})()
                for m in models_to_try
            ]
            try:
                from ..core.processing_scope import (
                    current as scope_now,
                    model_allowed_for_scope,
                )
                scope_now_val = scope_now()
            except Exception:
                scope_now_val = scope_label
                model_allowed_for_scope = None  # type: ignore[assignment]
            kept = []
            for target in pair_list:
                model_candidate = getattr(target, "model", None) or self._llm_model
                dest = getattr(target, "destination", None)
                if scope_now_val != "cloud":
                    allowed = False
                    try:
                        if model_allowed_for_scope is not None:
                            allowed = bool(model_allowed_for_scope(model_candidate))
                    except Exception:
                        allowed = False
                    if not allowed:
                        logger.error(
                            "Local pipeline: refuse model=%s dest=%s scope=%s "
                            "(not in LAN/device allow-list)",
                            model_candidate, dest, scope_now_val,
                        )
                        continue
                kept.append(target)
            pair_list = kept
            if not pair_list:
                _end_llm_wait()
                await sentence_queue.put(None)
                await tts_task
                await self._speak_chat_unavailable()
                self._drop_failed_user_turn()
                return False
            for i, target in enumerate(pair_list):
                model_candidate = getattr(target, "model", None) or self._llm_model
                dest = getattr(target, "destination", None)
                post_url = getattr(target, "url", None) or self._llm_url
                logger.info(
                    "Local pipeline: LLM attempt model=%s dest=%s scope=%s",
                    model_candidate, dest, scope_now_val,
                )
                payload = self._llm_request_payload(
                    user_text, model=model_candidate, destination=dest,
                )
                llm_headers = {"Content-Type": "application/json"}
                fallback_key = (
                    os.environ.get("OPENAI_API_KEY")
                    or os.environ.get("LOCAL_LLM_KEY")
                )
                try:
                    from ..core.processing_scope import key_for_url
                    llm_key = key_for_url(post_url, fallback_key)
                except Exception:
                    llm_key = fallback_key
                if llm_key:
                    llm_headers["Authorization"] = f"Bearer {llm_key}"
                has_next_model = i + 1 < len(pair_list)
                max_attempts = 2
                from ..core.processing_scope import device_chat_slot
                with device_chat_slot(dest):
                    for attempt in range(1, max_attempts + 1):
                      try:
                          async with self._http_client.stream(
                              "POST", post_url, headers=llm_headers, json=payload,
                              timeout=llm_httpx_timeout(),
                          ) as response:
                              if response.status_code == 429 or (
                                  500 <= int(response.status_code) <= 599
                              ):
                                  raise _llm_retry_from_response(response)
                              if response.status_code != 200:
                                  err_body = await response.aread()
                                  raise RuntimeError(
                                      f"LLM request ({model_candidate}) failed ({response.status_code}): "
                                      f"{err_body.decode("utf-8", "replace")[:200]}"
                                  )
                              if self._turn_lat is not None:
                                  self._turn_lat.llm_model_id = model_candidate
                              chunker = SentenceChunker()
                              pending_tools = await self._consume_chat_sse(
                                  response, chunker, sentence_queue,
                                  assistant_tokens, _end_llm_wait,
                                  apply_tools=True,
                                  first_content_s=llm_first_content_s(dest),
                              )
                              stream_succeeded = True
                              follow_dest = dest
                              follow_url = post_url
                              follow_headers = llm_headers
                              break
                      except LlmStreamDeadline as e:
                          # Do not retry: keep-alives would just burn another budget.
                          first_deadline = e
                          break
                      except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                          if self._turn_lat is not None:
                              self._turn_lat.retry += 1
                          logger.warning(
                              "Local pipeline LLM (%s) connect attempt %d/%d failed: "
                              "%s %r",
                              model_candidate, attempt, max_attempts,
                              type(e).__name__, e,
                          )
                          await self._reset_http_client(
                              f"connect:{type(e).__name__}")
                          if has_next_model:
                              break
                          if attempt == max_attempts:
                              first_deadline = LlmStreamDeadline("connect")
                              break
                          continue
                      except _LlmHttpRetry as e:
                          if self._turn_lat is not None:
                              self._turn_lat.retry += 1
                          last_http_retry = e
                          logger.warning(
                              "Local pipeline LLM (%s) HTTP %s attempt %d/%d: %s",
                              model_candidate, e.status, attempt, max_attempts,
                              e.reason,
                          )
                          short_after = (
                              e.retry_after is not None and e.retry_after <= 2.0
                          )
                          retry_primary = attempt < max_attempts and (
                              short_after or not has_next_model
                          )
                          if retry_primary:
                              await asyncio.sleep(http_backoff_s(
                                  attempt, e.retry_after))
                              continue
                          if has_next_model:
                              break
                          first_deadline = LlmStreamDeadline("http")
                          break
                      except (httpx.HTTPError, RuntimeError) as e:
                          if self._turn_lat is not None:
                              self._turn_lat.retry += 1
                          if assistant_tokens or (
                              attempt == max_attempts
                              and is_last_model_try(models_to_try, model_candidate)
                          ):
                              raise
                          logger.warning(
                              "Local pipeline LLM (%s) attempt %d/%d failed: %s; retrying...",
                              model_candidate,
                              attempt,
                              max_attempts,
                              e,
                          )
                          if attempt < max_attempts:
                              await asyncio.sleep(http_backoff_s(attempt))
                if stream_succeeded or first_deadline is not None:
                    break

            if stream_succeeded and not pending_tools:
                replaced = await self._after_text_reply(
                    user_text,
                    assistant_tokens,
                    dest=dest,
                    post_url=post_url,
                    llm_headers=llm_headers,
                    model=(payload.get("model") if payload else None)
                    or model_candidate,
                    end_llm_wait=_end_llm_wait,
                )
                if replaced:
                    judged = "".join(assistant_tokens).strip()
                    if judged:
                        await sentence_queue.put(judged)
            if stream_succeeded and pending_tools:
                tool_results = await self._apply_tool_calls(pending_tools)
                from .tool_confirm import confirmation_for
                confirm = confirmation_for(pending_tools, tool_results)
                if confirm:
                    confirm = prepare_speech_text(confirm)
                    assistant_tokens.append(confirm)
                    await sentence_queue.put(confirm)
                    pending_tools = []
            if stream_succeeded and pending_tools:
                from ..core.processing_scope import device_chat_slot as _slot
                # Same endpoint and destination as the turn that made the
                # tool call (a LAN proxy or device target, not LOCAL_LLM_URL).
                dest = follow_dest if follow_dest is not None else dest
                post_url = follow_url or post_url
                llm_headers = follow_headers or llm_headers
                follow = self._llm_request_payload(
                    user_text, min_history=1 + len(pending_tools),
                    tool_choice="none", destination=dest,
                )
                follow["model"] = payload.get("model") or self._llm_model
                # HarmonyError if tools are dropped while the messages
                # still carry the assistant tool call + results.
                with _slot(dest):
                    for follow_attempt in (1, 2):
                      try:
                          async with self._http_client.stream(
                              "POST", post_url, headers=llm_headers,
                              json=follow, timeout=llm_httpx_timeout(),
                          ) as response:
                              if response.status_code == 429 or (
                                  500 <= int(response.status_code) <= 599
                              ):
                                  raise _llm_retry_from_response(response)
                              if response.status_code != 200:
                                  err_body = await response.aread()
                                  raise RuntimeError(
                                      f"LLM follow-up failed ({response.status_code}): "
                                      f"{err_body.decode('utf-8', 'replace')[:200]}"
                                  )
                              await self._consume_chat_sse(
                                  response, SentenceChunker(), sentence_queue,
                                  assistant_tokens, _end_llm_wait,
                                  apply_tools=False,
                                  followup=True,
                              )
                          break
                      except LlmStreamDeadline:
                          break
                      except (httpx.ConnectError, httpx.ConnectTimeout) as e:
                          logger.warning(
                              "Local pipeline LLM follow-up connect attempt "
                              "%d/2 failed: %s %r",
                              follow_attempt, type(e).__name__, e,
                          )
                          await self._reset_http_client(
                              f"follow-up-connect:{type(e).__name__}")
                      except _LlmHttpRetry as e:
                          last_http_retry = e
                          logger.warning(
                              "Local pipeline LLM follow-up HTTP %s "
                              "attempt %d/2: %s",
                              e.status, follow_attempt, e.reason,
                          )
                          if follow_attempt < 2:
                              await asyncio.sleep(http_backoff_s(
                                  follow_attempt, e.retry_after))
                      except (httpx.HTTPError, RuntimeError) as e:
                          logger.warning(
                              "Local pipeline LLM follow-up attempt %d/2 failed: %s",
                              follow_attempt, e,
                          )
                if not assistant_tokens:
                    line = (
                        FALLBACK_SLEEP_LINE
                        if any(c.get("name") in _SLEEP_TOOL_NAMES
                               for c in pending_tools)
                        else FALLBACK_TOOL_LINE
                    )
                    line = prepare_speech_text(line)
                    assistant_tokens.append(line)
                    await sentence_queue.put(line)
            elif first_deadline is not None and not assistant_tokens:
                line = prepare_speech_text(FALLBACK_THINKING_LINE)
                assistant_tokens.append(line)
                await sentence_queue.put(line)

        except asyncio.CancelledError:
            _end_llm_wait()
            # Issue #56 (C7): barge-in — cancel the TTS worker instead of
            # awaiting it, so no more audio for this turn is synthesised and
            # queued after the drain. Drop the stashed Sleep verb: the
            # confirmation was not spoken (issue #147 / #149).
            tts_task.cancel()
            self._set_reply_playback(False)
            raise
        except BaseException:
            _end_llm_wait()
            # LLM failure: still speak what was already generated, then raise.
            await sentence_queue.put(None)
            await tts_task
            await self._wait_for_queued_playback()
            _mode_tool.flush_deferred_mode_writes()
            raise
        else:
            _end_llm_wait()
            # Signal TTS worker completion and await it
            await sentence_queue.put(None)
            await tts_task
            # Sleep clears the player queue; wait until playback has actually
            # ended, not just until synthesis finished (issue #149).
            await self._wait_for_queued_playback()
            _mode_tool.flush_deferred_mode_writes()
        finally:
            _mode_tool.defer_mode_writes(False)
            if self._turn_lat is not None:
                if self._turn_lat.llm_total_s is None:
                    self._turn_lat.mark_llm_total()
                self._turn_lat.emit()
            self._set_reply_playback(False)

        if not self._is_current_gen(gen):
            return False
        if stream_succeeded:
            get_circuit().note_success()
            assistant_full_text = "".join(assistant_tokens).strip()
            if assistant_full_text:
                self.conversation_history.append(
                    {"role": "assistant", "content": assistant_full_text})
                await self.output_queue.put(AdditionalOutputs(
                    {"role": "assistant", "content": assistant_full_text}))
            return True
        if last_http_retry is not None:
            get_circuit().note_http_failure(last_http_retry.retry_after)
        self._drop_failed_user_turn()
        return False

    async def _tts_worker(self, sentence_queue: asyncio.Queue[Optional[str]],
                          gen: Optional[int] = None,
                          directive: Optional[str] = None) -> None:
        """Synthesize sentences sequentially to maintain contiguous audio ordering.

        ``directive`` is set when the turn was an internal cue (for example
        the wave hello). A sentence that restates that cue is not spoken and
        is logged as a warning.
        """
        from .directive_echo import restates_directive

        def _is_cue_echo(text: str) -> bool:
            if not restates_directive(text, directive):
                return False
            logger.warning(
                "Reply restated the internal cue; not speaking it: %r",
                text[:160],
            )
            return True
        # Per-turn sanitizer: do not reset self._speech_sanitizer (that
        # races the next _run_llm_and_tts). Signature of _stream_tts_sentence
        # stays (sentence, gen=) so test doubles keep working.
        san = SpeechTextSanitizer()
        self._tts_turn_sanitizer = san
        try:
            while True:
                sentence = await sentence_queue.get()
                if sentence is None:
                    leftover = san.flush().text
                    sentence_queue.task_done()
                    if (leftover and self._is_current_gen(gen)
                            and not _is_cue_echo(leftover)):
                        try:
                            if gen is None:
                                await self._stream_tts_sentence(leftover)
                            else:
                                await self._stream_tts_sentence(leftover, gen=gen)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            logger.error("Error synthesizing leftover sentence %r: %s",
                                         leftover, e)
                    break
                if not self._is_current_gen(gen):
                    # Superseded by a barge-in: stop synthesising this turn.
                    sentence_queue.task_done()
                    break
                if _is_cue_echo(sentence):
                    sentence_queue.task_done()
                    continue
                try:
                    if gen is None:
                        await self._stream_tts_sentence(sentence)
                    else:
                        await self._stream_tts_sentence(sentence, gen=gen)
                except asyncio.CancelledError:
                    sentence_queue.task_done()
                    raise
                except Exception as e:
                    logger.error("Error synthesizing sentence %r: %s", sentence, e)
                finally:
                    sentence_queue.task_done()
        finally:
            if getattr(self, "_tts_turn_sanitizer", None) is san:
                self._tts_turn_sanitizer = None

        # Let head wobbler settle after audio finishes
        if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
            try:
                self.deps.head_wobbler.request_reset_after_current_audio()
            except Exception:
                pass
        elif self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
            try:
                self.deps.movement_manager.set_speech_offsets((0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
            except Exception:
                pass

    def _default_speech_target(self) -> SpeechTarget:
        """The robot-wide audio.cpp-hub target this handler was built with."""
        from ..tts.network_config import network_seed, network_voice
        return SpeechTarget(
            provider=pipeline_map.TTS_AUDIOCPP,
            url=self._tts_url,
            key=os.environ.get("REACHY_TTS_NETWORK_KEY") or os.environ.get("LOCAL_TTS_KEY"),
            model=self._tts_model,
            voice=network_voice(),
            seed=network_seed(),
        )

    async def _wait_for_queued_playback(self) -> None:
        """Block until queued PCM should have left the speaker (issue #149).

        ``_tts_play_until`` is a monotonic clock of queued audio. Sleep
        until that instant plus a short slack, capped so a stuck clock
        cannot hang the turn. Barge-in cancels this wait and the finally
        block still discards a deferred Sleep.
        """
        deadline = float(getattr(self, "_tts_play_until", 0.0) or 0.0)
        if deadline <= 0:
            return
        remain = min(
            _PLAYBACK_WAIT_CAP_S,
            max(0.0, deadline + _PLAYBACK_SLACK_S - self._now()),
        )
        try:
            if remain > 0:
                await asyncio.sleep(remain)
        finally:
            self._set_reply_playback(False)

    def _reset_speech_sanitizer(self) -> None:
        self._speech_sanitizer = SpeechTextSanitizer()

    def _prepare_speech_chunk(self, sentence: str) -> str:
        """Sanitize one streamed sentence, holding split markdown markers."""
        san = getattr(self, "_tts_turn_sanitizer", None)
        if san is None:
            san = SpeechTextSanitizer()
        return san.feed(sentence or "").text

    def _flush_speech_chunk(self) -> str:
        san = getattr(self, "_tts_turn_sanitizer", None)
        if san is None:
            return ""
        return san.flush().text

    async def _stream_tts_sentence(self, sentence: str, gen: Optional[int] = None) -> None:
        """Synthesise one sentence on the live wake-word's TTS target.

        The target comes from ``wakewords.pipeline_map`` (persona == wake id):
        audio.cpp-hub by default, or openai-f5-tts. An F5 failure that happens
        before any audio was queued falls back to the hub for this sentence and
        parks F5 for a minute, so a powered-off GPU PC costs one timeout.
        """
        try:
            from ..core import obs_status
            obs_status.note_reply_text(f"{sentence} ", "local")
        except Exception:
            pass
        sentence = remote_stt.sanitize_tts_speaker_labels(
            normalize_tts_text(self._prepare_speech_chunk(sentence)))
        if not sentence or not is_speakable_tts_text(sentence):
            return
        if not self._playback_allowed():
            logger.info("Local pipeline TTS: playback blocked (sleep/estop/lock)")
            return
        await self._yield_think_filler()
        targets = speech_targets(
            pipeline_map.current_pipeline(), self._default_speech_target(), self._f5_health,
        )
        try:
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import filter_http_targets, key_for_url, tts_targets
            if scope_now() == "device":
                targets = []
            proxy_tts = tts_targets() if targets else []
            if proxy_tts:
                from ..tts.speech_target import SpeechTarget
                from ..wakewords import pipeline_map as _pmap
                pref: list = []
                for t in proxy_tts:
                    pref.append(SpeechTarget(
                        provider=_pmap.TTS_AUDIOCPP,
                        url=t.url,
                        key=key_for_url(
                            t.url,
                            os.environ.get("REACHY_TTS_NETWORK_KEY")
                            or os.environ.get("LOCAL_TTS_KEY")
                            or "",
                        ) or None,
                        model=t.model,
                        voice=t.voice or None,
                    ))
                seen = {getattr(x, "url", None) for x in pref}
                targets = pref + [x for x in targets if getattr(x, "url", None) not in seen]
            targets = filter_http_targets("tts", targets)
        except Exception:
            pass
        if not targets:
            logger.info("Local pipeline TTS: no allowed HTTP target (scope); onboard")
            await self._stream_tts_onboard(sentence, gen)
            return
        last_exc: Optional[BaseException] = None
        for i, target in enumerate(targets):
            try:
                t_synth = self._now()
                await self._stream_tts_to(sentence, gen, target)
                if self._turn_lat is not None:
                    play_sr = target.sample_rate or self.SAMPLE_RATE
                    samples = float(getattr(self, "_tts_play_samples", 0) or 0)
                    self._turn_lat.note_sentence(
                        synth_ms=(self._now() - t_synth) * 1000.0,
                        audio_s=samples / float(play_sr or self.SAMPLE_RATE),
                        engine=target.provider,
                        voice=target.voice or "",
                        seed=target.seed,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last_exc = e
                is_f5 = target.provider == pipeline_map.TTS_F5
                if is_f5:
                    self._f5_health.failed(f"{type(e).__name__}: {e}"[:200])
                if getattr(self, "_tts_play_bytes", 0) == 0 and i + 1 < len(targets):
                    logger.warning(
                        "TTS target %s failed (%s: %s); falling back to %s",
                        target.provider, type(e).__name__, e, targets[i + 1].provider,
                    )
                    continue
                raise
            else:
                if target.provider == pipeline_map.TTS_F5:
                    self._f5_health.ok()
                return
        if last_exc is not None:  # pragma: no cover - loop always returns/raises
            raise last_exc

    async def _stream_tts_onboard(self, sentence: str, gen: Optional[int] = None) -> None:
        """Espeak when HTTP TTS is out of scope. Never opens sockets.

        Piper can pull voices from Hugging Face on first use, so device
        scope stays on espeak (already on the Pi, no outbound).
        """
        sentence = (sentence or "").strip()
        if not sentence:
            return
        try:
            from ..tts.engines import EspeakEngine
            wav = EspeakEngine().synthesize_to_wav(sentence)
        except Exception:
            logger.info("Local pipeline TTS: onboard espeak unavailable")
            return
        if wav is None:
            logger.info("Local pipeline TTS: onboard espeak produced no wav")
            return
        try:
            with wave.open(str(wav), "rb") as wf:
                sr = int(wf.getframerate() or self.SAMPLE_RATE)
                pcm = wf.readframes(wf.getnframes())
        except Exception:
            logger.info("Local pipeline TTS: onboard wav unreadable")
            return
        if len(pcm) < 2:
            return
        pcm_chunk = np.frombuffer(pcm, dtype=np.int16).reshape(1, -1)
        if not self._is_current_gen(gen):
            return
        mark_conversation_activity()
        await self.output_queue.put((sr, pcm_chunk))
        n = int(pcm_chunk.size)
        self._note_tts_queued(n, sr)
        self._tts_play_bytes = n * 2
        self._tts_play_samples = n

    async def _stream_tts_to(self, sentence: str, gen: Optional[int],
                             target: SpeechTarget) -> None:
        """Stream ``sentence`` from ``target`` and push PCM frames into the output queue."""
        sentence = sentence.strip()
        logger.info("Local pipeline TTS synthesizing via %s: %r", target.provider, sentence)
        self._tts_play_bytes = 0
        self._tts_play_samples = 0
        play_sr = target.sample_rate or self.SAMPLE_RATE

        instructions = (
            os.environ.get("REACHY_TTS_NETWORK_INSTRUCTIONS")
            or os.environ.get("LOCAL_TTS_INSTRUCTIONS")
        )
        payload = target.payload(sentence, instructions)
        tts_headers = target.headers()

        async with self._http_client.stream(
            "POST", target.url, headers=tts_headers, json=payload,
            timeout=httpx.Timeout(10.0, connect=5.0, read=target.first_byte_timeout_s),
        ) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"TTS request failed ({response.status_code}): {err_body.decode("utf-8", "replace")[:200]}"
                )

            header_parsed = False
            raw_pcm_mode = False
            raw_buffer = bytearray()
            # Bare int16 PCM carries no rate: trust X-Sample-Rate (openai-f5-tts
            # sends 16 kHz), then the target's known rate, then the pipeline rate.
            resp_headers = getattr(response, "headers", None) or {}
            sample_rate = target.sample_rate or self.SAMPLE_RATE
            try:
                hdr_sr = int(resp_headers.get("x-sample-rate") or 0)
            except (TypeError, ValueError, AttributeError):
                hdr_sr = 0
            if hdr_sr in _PCM_RATES:
                sample_rate = hdr_sr
                play_sr = hdr_sr
            # Decide WAV vs raw PCM after we have enough bytes (or stream ends).
            content_type = (resp_headers.get("content-type") or "").lower()
            prefer_raw = "wav" not in content_type and (
                "pcm" in content_type or "octet-stream" in content_type
                or "l16" in content_type
            )

            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                raw_buffer.extend(chunk)

                if not header_parsed and not raw_pcm_mode:
                    done, sr = _try_strip_wav_header(raw_buffer)
                    if done:
                        header_parsed = True
                        if sr:
                            sample_rate = sr
                            play_sr = sr
                    elif prefer_raw and len(raw_buffer) >= 4:
                        # Hub returned raw int16 PCM (no RIFF header).
                        raw_pcm_mode = True
                        header_parsed = True
                    elif len(raw_buffer) >= 12 and not (
                        raw_buffer.startswith(b"RIFF") and raw_buffer[8:12] == b"WAVE"
                    ):
                        # Not a WAV — treat as raw PCM at the pipeline rate.
                        raw_pcm_mode = True
                        header_parsed = True
                    else:
                        # Incomplete WAV header — keep buffering.
                        continue

                # Parse 16-bit PCM frames
                n_samples = len(raw_buffer) // 2
                if n_samples > 0:
                    valid_bytes = n_samples * 2
                    pcm_bytes = bytes(raw_buffer[:valid_bytes])
                    del raw_buffer[:valid_bytes]

                    pcm_chunk = np.frombuffer(pcm_bytes, dtype=np.int16).reshape(1, -1)

                    # Trigger head_wobbler or speech offsets
                    if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
                        try:
                            self.deps.head_wobbler.feed_pcm(pcm_chunk, sample_rate)
                        except Exception:
                            pass
                    elif self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                        try:
                            rms = float(np.sqrt(np.mean(pcm_chunk.astype(np.float32) ** 2)))
                            pitch = -0.04 * min(1.0, rms / 4000.0)
                            self.deps.movement_manager.set_speech_offsets((0.0, 0.0, 0.0, 0.0, pitch, 0.0))
                        except Exception:
                            pass

                    if not self._is_current_gen(gen):
                        return  # barge-in: drop the rest of this sentence
                    mark_conversation_activity()
                    await self.output_queue.put((sample_rate, pcm_chunk))
                    # Observability: prove PCM reached the play path (bytes +
                    # duration of this chunk). Cumulative per-sentence below.
                    n = int(pcm_chunk.size)
                    self._note_tts_queued(n, sample_rate)
                    self._tts_play_bytes = getattr(self, "_tts_play_bytes", 0) + n * 2
                    self._tts_play_samples = getattr(self, "_tts_play_samples", 0) + n

            # Stream ended: if we never saw a WAV header but still hold bytes,
            # play them as raw PCM (hub often streams bare int16).
            if not header_parsed and len(raw_buffer) >= 2:
                done, sr = _try_strip_wav_header(raw_buffer)
                if done and sr:
                    sample_rate = sr
                    play_sr = sr
                n_samples = len(raw_buffer) // 2
                if n_samples > 0:
                    pcm_bytes = bytes(raw_buffer[: n_samples * 2])
                    pcm_chunk = np.frombuffer(pcm_bytes, dtype=np.int16).reshape(1, -1)
                    if not self._is_current_gen(gen):
                        return
                    mark_conversation_activity()
                    await self.output_queue.put((sample_rate, pcm_chunk))
                    n = int(pcm_chunk.size)
                    self._note_tts_queued(n, sample_rate)
                    self._tts_play_bytes = getattr(self, "_tts_play_bytes", 0) + n * 2
                    self._tts_play_samples = getattr(self, "_tts_play_samples", 0) + n

        dur = self._tts_play_samples / float(play_sr or self.SAMPLE_RATE)
        logger.info(
            "Local pipeline TTS queued for play: %d PCM bytes (%.2fs @ %d Hz) for %r",
            self._tts_play_bytes, dur, int(play_sr or self.SAMPLE_RATE), sentence,
        )
        if self._tts_play_bytes == 0:
            logger.warning(
                "Local pipeline TTS produced no PCM for %r — speaker will be silent",
                sentence,
            )

    def _set_reply_playback(self, active: bool) -> None:
        if barge_signal is None:
            return
        try:
            barge_signal.set_reply_playback(active)
        except Exception:
            pass

    def _note_tts_queued(self, n_samples: int, sample_rate: int) -> None:
        """Issue #61: track when the queued reply audio will finish playing."""
        try:
            if self._turn_lat is not None:
                self._turn_lat.mark_tts_first()
            self._stop_think_cue("first_audio")
            now = self._now()
            base = max(getattr(self, "_tts_play_until", 0.0), now)
            self._tts_play_until = base + n_samples / float(sample_rate or self.SAMPLE_RATE)
            self._set_reply_playback(True)
        except Exception:
            pass

    async def inject_text(self, role: str, text: str) -> None:
        """Inject user or system text directly into the conversation session."""
        logger.info("Local pipeline: inject_text called (role=%s, text=%r)", role, text)
        mark_conversation_activity()
        if role == "user":
            # Interrupt BEFORE queueing the new user text so the barge-in drain
            # cannot swallow it.
            if self._current_turn_task and not self._current_turn_task.done():
                self._interrupt_active_turn("text injected mid-turn")
            await self.output_queue.put(AdditionalOutputs({"role": "user", "content": text}))
            self.conversation_history.append({"role": "user", "content": text})
            self._turn_audio, self._turn_stats, self._turn_transcribed = None, None, True
            self._begin_turn_latency()
            self._arm_think_cue()
            self._current_turn_task = asyncio.create_task(self._wrap_coroutine_safe(self._run_llm_and_tts(text)))
        else:
            self.conversation_history.append({"role": "system", "content": text})

    async def apply_personality(self, profile: str | None) -> str:
        """Apply a personality profile."""
        try:
            from reachy_mini_conversation_app.config import set_custom_profile
            set_custom_profile(profile)
            logger.info("Local pipeline applied personality profile: %s", profile)
            return f"Applied personality profile: {profile or "default"}."
        except Exception as e:
            logger.warning("Failed to set personality profile %s: %s", profile, e)
            return f"Failed to apply personality: {e}"

    async def get_available_voices(self) -> list[str]:
        """Return voices available for the active backend."""
        return [self._current_voice or self._tts_model]

    def get_current_voice(self) -> str:
        """Return the current voice."""
        return self._current_voice

    async def change_voice(self, voice: str) -> str:
        """Change the current voice."""
        self._current_voice = voice
        self._tts_model = normalize_tts_model(voice)
        logger.info("Local pipeline changed voice to: %s", voice)
        return f"Voice changed to {voice}."
