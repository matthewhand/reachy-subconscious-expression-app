"""Local pipeline conversation handler for Reachy.

Implements ConversationHandler connecting:
  1. Audio Input & VAD (webrtcvad / RMS fallback)
  2. STT via Whisper transcription service (primary + fallback)
  3. LLM via local OpenAI-compatible chat completion service (streaming)
  4. TTS via Breeze TTS on audio.cpp-hub (streaming 24kHz PCM)
"""

from __future__ import annotations

import asyncio
import base64
from collections import deque
import io
import json
import logging
import os
import re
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

try:
    from reachy_subconscious_expression_app.conscious.conv_activity import mark_conversation_activity
except Exception:
    def mark_conversation_activity() -> None:
        pass

try:
    import webrtcvad
except ImportError:
    webrtcvad = None

logger = logging.getLogger(__name__)

# audio.cpp-hub advertises the streaming Breeze instance as "breeze-stream".
# Older env/docs used "breeze" / "breeze-tts" for the offline instance.
_TTS_MODEL_ALIASES = {
    "breeze": "breeze-stream",
    "breeze-tts": "breeze-stream",
    "breeze_tts": "breeze-stream",
    "breeze-streaming": "breeze-stream",
}
_PCM_RATES = (8000, 16000, 22050, 24000, 32000, 44100, 48000)


def normalize_tts_model(model: str | None) -> str:
    """Map legacy Breeze ids onto the live hub streaming model name."""
    name = (model or "").strip() or "breeze-stream"
    return _TTS_MODEL_ALIASES.get(name, name)


def _try_strip_wav_header(buf: bytearray) -> tuple[bool, int | None]:
    """If ``buf`` holds a complete RIFF/WAV header, strip it.

    Returns (done, sample_rate). ``done`` is False while the header is still
    incomplete. sample_rate is taken from the fmt chunk when present.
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


class SentenceChunker:
    """Buffers streaming LLM tokens and yields sentence/clause chunks split by punctuation."""

    # Punctuation: . ! ? , \n and Chinese punctuation 。 ！ ？ ， ； :
    PUNCT_SPLIT_REGEX = re.compile(r"([.!?,;\n。！？，；:])")

    def __init__(self, min_chunk_len: int = 2, max_buffer_chars: int = 120) -> None:
        self.min_chunk_len = min_chunk_len
        self.max_buffer_chars = max_buffer_chars
        self.buffer = ""

    def feed(self, text: str) -> list[str]:
        """Feed a new token delta into the buffer and return any completed chunks."""
        self.buffer += text
        chunks: list[str] = []
        while True:
            m = self.PUNCT_SPLIT_REGEX.search(self.buffer)
            if not m:
                # If buffer is getting too long without punctuation, split at the last space
                if len(self.buffer) > self.max_buffer_chars:
                    last_space = self.buffer.rfind(" ")
                    if last_space > self.min_chunk_len:
                        part = self.buffer[:last_space].strip()
                        self.buffer = self.buffer[last_space:].lstrip()
                        if len(part) >= self.min_chunk_len:
                            chunks.append(part)
                        continue
                break

            idx = m.end()
            # Avoid splitting within decimal numbers (e.g. 3.14) or digit groupings (e.g. 1,000)
            if m.group(1) in (".", ",") and 0 < m.start() < len(self.buffer) - 1:
                if self.buffer[m.start() - 1].isdigit() and self.buffer[m.start() + 1].isdigit():
                    m2 = self.PUNCT_SPLIT_REGEX.search(self.buffer, idx)
                    if m2:
                        idx = m2.end()
                    else:
                        break

            part = self.buffer[:idx].strip()
            self.buffer = self.buffer[idx:].lstrip()
            if len(part) >= self.min_chunk_len:
                chunks.append(part)

        return chunks

    def flush(self) -> str:
        """Flush remaining text in buffer at end of stream."""
        res = self.buffer.strip()
        self.buffer = ""
        return res


class _ToolCallAccumulator:
    """Assemble streamed OpenAI-style ``delta.tool_calls`` fragments."""

    def __init__(self) -> None:
        self._by_index: dict[int, dict[str, Any]] = {}

    def feed(self, tool_calls: Any) -> None:
        if not tool_calls:
            return
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            idx = int(tc.get("index") or 0)
            slot = self._by_index.setdefault(
                idx,
                {
                    "id": "",
                    "type": "function",
                    "function": {"name": "", "arguments": ""},
                },
            )
            if tc.get("id"):
                slot["id"] = str(tc["id"])
            if tc.get("type"):
                slot["type"] = str(tc["type"])
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            if fn.get("name"):
                slot["function"]["name"] += str(fn["name"])
            if fn.get("arguments"):
                slot["function"]["arguments"] += str(fn["arguments"])

    def finished(self) -> list[dict[str, Any]]:
        return [self._by_index[i] for i in sorted(self._by_index)]

    def __bool__(self) -> bool:
        return bool(self._by_index)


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
        self._current_voice = startup_voice or "breeze-tts"

        # Endpoints and models
        raw_stt_url = (
            stt_url
            or os.environ.get("LOCAL_STT_URL")
            or os.environ.get("LOCAL_STT_PRIMARY")
            or "http://10.0.0.32:9002/v1/audio/transcriptions"
        ).rstrip("/")
        if raw_stt_url.endswith("/audio/transcriptions"):
            self._stt_url = raw_stt_url
        else:
            self._stt_url = f"{raw_stt_url}/audio/transcriptions"

        raw_stt_fb = (
            stt_fallback_url
            or os.environ.get("LOCAL_STT_FALLBACK_URL")
            or os.environ.get("LOCAL_STT_FALLBACK")
            or "http://10.0.0.30:8000/v1/audio/transcriptions"
        ).rstrip("/")
        if raw_stt_fb.endswith("/audio/transcriptions"):
            self._stt_fallback_url = raw_stt_fb
        else:
            self._stt_fallback_url = f"{raw_stt_fb}/audio/transcriptions"

        raw_llm_url = (llm_url or os.environ.get("LOCAL_LLM_URL", "http://10.0.0.30:8000/v1")).rstrip("/")
        if raw_llm_url.endswith("/chat/completions"):
            self._llm_url = raw_llm_url
        else:
            self._llm_url = f"{raw_llm_url}/chat/completions"

        self._llm_model = llm_model or os.environ.get("LOCAL_LLM_MODEL", "qwen3.8-27b")
        self._llm_fallback_model = (
            os.environ.get("LOCAL_LLM_FALLBACK_MODEL")
            or os.environ.get("LOCAL_LLM_FALLBACK")
            or None
        )

        raw_tts_url = (
            tts_url
            or os.environ.get("LOCAL_TTS_URL")
            or os.environ.get("REACHY_TTS_NETWORK_URL")
            or "http://10.0.0.36:18080/v1/audio/speech"
        ).rstrip("/")
        if raw_tts_url.endswith("/audio/speech"):
            self._tts_url = raw_tts_url
        else:
            self._tts_url = f"{raw_tts_url}/audio/speech"

        self._tts_model = normalize_tts_model(
            tts_model
            or os.environ.get("REACHY_TTS_NETWORK_MODEL")
            or os.environ.get("LOCAL_TTS_MODEL")
            or "breeze-stream"
        )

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

        # Queues and lifecycle
        self._running = False
        self.output_queue: asyncio.Queue[QueueItem] = asyncio.Queue()
        self._clear_queue = self._drain_output_queue
        self._current_turn_task: Optional[asyncio.Task[None]] = None
        self._http_client: Optional[httpx.AsyncClient] = None
        self.conversation_history: list[dict[str, str]] = []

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
        logger.info(
            "LocalPipelineHandler starting up (STT=%s, LLM=%s, TTS=%s)",
            self._stt_url,
            self._llm_url,
            self._tts_url,
        )
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
            )

    async def shutdown(self) -> None:
        """Shut down the local pipeline handler."""
        self._running = False
        logger.info("LocalPipelineHandler shutting down")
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
        """Drain any pending items from the output queue."""
        while not self.output_queue.empty():
            try:
                self.output_queue.get_nowait()
                self.output_queue.task_done()
            except Exception:
                break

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

    async def receive(self, frame: AudioFrame) -> None:
        """Receive an input audio frame and accumulate speech utterances via VAD."""
        sample_rate, audio_data = frame
        if audio_data is None or len(audio_data) == 0:
            return

        # Ensure 1D int16 array
        if audio_data.ndim > 1:
            if audio_data.shape[0] in (1, 2) and audio_data.shape[1] > audio_data.shape[0]:
                audio_data = audio_data.mean(axis=0).astype(np.int16)
            else:
                audio_data = audio_data.mean(axis=-1).astype(np.int16)
        else:
            audio_data = np.asarray(audio_data, dtype=np.int16)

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

        self._vad_byte_buffer.extend(pcm_16k.tobytes())

        # Process 20ms chunks (640 bytes)
        while len(self._vad_byte_buffer) >= self._frame_bytes:
            chunk_bytes = bytes(self._vad_byte_buffer[: self._frame_bytes])
            del self._vad_byte_buffer[: self._frame_bytes]

            is_speech = self._detect_speech(chunk_bytes)
            if is_speech:
                mark_conversation_activity()
                if not self._is_speaking:
                    self._is_speaking = True
                    self._silence_frames = 0
                    logger.info("Local pipeline: voice activity detected")
                    self._current_utterance = list(self._preroll_buffer)
                    if self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                        try:
                            self.deps.movement_manager.set_listening(True)
                        except Exception:
                            pass
                else:
                    self._silence_frames = 0
                self._current_utterance.append(chunk_bytes)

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
                    self._trigger_turn_processing(utterance_bytes)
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
                            logger.info("Local pipeline: speech completed (%.2fs), transcribing with Whisper...", len(utterance_bytes) / 32000.0)
                            self._trigger_turn_processing(utterance_bytes)
                else:
                    self._preroll_buffer.append(chunk_bytes)

    def _trigger_turn_processing(self, audio_bytes: bytes) -> None:
        """Trigger asynchronous turn processing, interrupting any ongoing response."""
        if self._current_turn_task and not self._current_turn_task.done():
            logger.info("Local pipeline: user interrupted previous turn; cancelling active turn.")
            self._current_turn_task.cancel()
            self._drain_output_queue()
            if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
                try:
                    self.deps.head_wobbler.reset()
                except Exception:
                    pass

        self._current_turn_task = asyncio.create_task(self._process_turn(audio_bytes))

    async def _process_turn(self, audio_bytes: bytes) -> None:
        """Process one speech turn: STT -> LLM -> Streaming TTS."""
        try:
            wav_bytes = self._pcm_to_wav(audio_bytes, sample_rate=16000)
            transcript = await self._transcribe_audio(wav_bytes)
            if not transcript or not transcript.strip():
                logger.debug("Local pipeline: STT returned empty transcript; skipping turn.")
                return

            transcript = transcript.strip()
            logger.info("Local pipeline user transcript: %r", transcript)

            mark_conversation_activity()
            await self.output_queue.put(AdditionalOutputs({"role": "user", "content": transcript}))
            self.conversation_history.append({"role": "user", "content": transcript})

            await self._run_llm_and_tts(transcript)
        except asyncio.CancelledError:
            logger.debug("Local pipeline: turn processing cancelled.")
            raise
        except Exception as e:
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

    async def _transcribe_audio(self, wav_bytes: bytes) -> str:
        """Transcribe WAV audio with primary Whisper endpoint and fallback."""
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0)
            )

        # 1. Primary STT
        try:
            files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
            data = {"model": "whisper-1"}
            stt_headers = {}
            stt_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LOCAL_STT_KEY")
            if stt_key:
                stt_headers["Authorization"] = f"Bearer {stt_key}"
            resp = await self._http_client.post(self._stt_url, headers=stt_headers, files=files, data=data, timeout=15.0)
            if resp.status_code == 200:
                text = resp.json().get("text", "")
                if text:
                    return text
            else:
                logger.warning(
                    "Primary STT at %s returned HTTP %d: %s",
                    self._stt_url,
                    resp.status_code,
                    resp.text[:120],
                )
        except Exception as e:
            logger.warning(
                "Primary STT at %s failed: %s; attempting fallback %s",
                self._stt_url,
                e,
                self._stt_fallback_url,
            )

        # 2. Fallback STT
        try:
            files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
            for model_name in ("whisper", "whisper-1"):
                try:
                    resp = await self._http_client.post(
                        self._stt_fallback_url,
                        files=files,
                        data={"model": model_name},
                        timeout=15.0,
                    )
                    if resp.status_code == 200:
                        text = resp.json().get("text", "")
                        if text:
                            return text
                except Exception:
                    continue
        except Exception as e:
            logger.error("Fallback STT at %s failed: %s", self._stt_fallback_url, e)

        return ""

    def _get_instructions(self) -> str:
        """Fetch system instructions from prompts library or fallback."""
        try:
            from reachy_mini_conversation_app.prompts import get_session_instructions
            instructions = get_session_instructions()
            if instructions and isinstance(instructions, str):
                return instructions
        except BaseException as e:
            logger.warning("Could not load session instructions (%s); using default", e)
        return (
            "You are Reachy, a friendly, expressive, and helpful robot assistant. "
            "Keep your responses conversational, concise, and natural."
        )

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

    def _chat_tools(self) -> list[dict[str, Any]]:
        try:
            from . import tool_catalog
            return tool_catalog.chat_completion_specs()
        except Exception:
            return []

    async def _run_llm_and_tts(self, user_text: str) -> None:
        """Stream chat completions from LLM, run catalog tools, then stream TTS."""
        logger.info("Local pipeline: _run_llm_and_tts starting (user_text=%r, model=%s)", user_text, self._llm_model)
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
            )

        system_prompt = self._get_instructions()
        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        messages.extend(self.conversation_history[-20:])

        llm_headers = {"Content-Type": "application/json"}
        llm_key = os.environ.get("OPENAI_API_KEY") or os.environ.get("LOCAL_LLM_KEY")
        if llm_key:
            llm_headers["Authorization"] = f"Bearer {llm_key}"

        models_to_try = [self._llm_model]
        if self._llm_fallback_model and self._llm_fallback_model != self._llm_model:
            models_to_try.append(self._llm_fallback_model)

        tools = self._chat_tools()
        sentence_queue: asyncio.Queue[Optional[str]] = asyncio.Queue()
        tts_task = asyncio.create_task(self._tts_worker(sentence_queue))
        assistant_tokens: list[str] = []
        spoken = ""

        try:
            from . import tool_catalog
            for round_i in range(8):
                payload: dict[str, Any] = {
                    "model": self._llm_model,
                    "messages": messages,
                    "stream": True,
                }
                if tools:
                    payload["tools"] = tools
                    payload["tool_choice"] = "auto"

                content, tool_calls = await self._stream_llm_round(
                    payload, llm_headers, models_to_try, sentence_queue=sentence_queue,
                    assistant_tokens=assistant_tokens,
                )
                if tool_calls:
                    messages.append({
                        "role": "assistant",
                        "content": content or None,
                        "tool_calls": tool_calls,
                    })
                    for tc in tool_calls:
                        name = ((tc.get("function") or {}).get("name") or "")
                        raw_args = ((tc.get("function") or {}).get("arguments") or "{}")
                        call_id = tc.get("id") or f"call-{round_i}-{name}"
                        logger.info("Local pipeline tool call: %s", name)
                        result = await tool_catalog.dispatch(name, raw_args, self.deps)
                        messages.append({
                            "role": "tool",
                            "tool_call_id": call_id,
                            "content": json.dumps(result),
                        })
                    assistant_tokens.clear()
                    continue

                spoken = "".join(assistant_tokens).strip() or content.strip()
                break
        finally:
            await sentence_queue.put(None)
            await tts_task

        if spoken:
            self.conversation_history.append({"role": "assistant", "content": spoken})
            await self.output_queue.put(AdditionalOutputs({"role": "assistant", "content": spoken}))

    async def _stream_llm_round(
        self,
        payload: dict[str, Any],
        llm_headers: dict[str, str],
        models_to_try: list[str],
        *,
        sentence_queue: asyncio.Queue[Optional[str]],
        assistant_tokens: list[str],
    ) -> tuple[str, list[dict[str, Any]]]:
        """One streamed chat-completions round. Returns (content, tool_calls).

        Speakable tokens are queued for TTS only when the round has no tool calls.
        """
        last_error: Exception | None = None
        for model_candidate in models_to_try:
            payload["model"] = model_candidate
            for attempt in range(1, 3):
                try:
                    return await self._consume_llm_stream(
                        payload, llm_headers, sentence_queue, assistant_tokens,
                    )
                except (httpx.HTTPError, RuntimeError) as e:
                    last_error = e
                    if assistant_tokens or (
                        attempt == 2 and model_candidate == models_to_try[-1]
                    ):
                        raise
                    logger.warning(
                        "Local pipeline LLM (%s) attempt %d/2 failed: %s; retrying...",
                        model_candidate, attempt, e,
                    )
                    await asyncio.sleep(1.0)
        if last_error:
            raise last_error
        return "", []

    async def _consume_llm_stream(
        self,
        payload: dict[str, Any],
        llm_headers: dict[str, str],
        sentence_queue: asyncio.Queue[Optional[str]],
        assistant_tokens: list[str],
    ) -> tuple[str, list[dict[str, Any]]]:
        assert self._http_client is not None
        tool_acc = _ToolCallAccumulator()
        chunker = SentenceChunker()
        content_parts: list[str] = []
        async with self._http_client.stream(
            "POST", self._llm_url, headers=llm_headers, json=payload, timeout=60.0
        ) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"LLM request ({payload.get('model')}) failed ({response.status_code}): "
                    f"{err_body.decode('utf-8', 'replace')[:200]}"
                )
            async for line in response.aiter_lines():
                if not line or line.startswith(":"):
                    continue
                if not line.startswith("data: "):
                    continue
                data_str = line[6:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    chunk_obj = json.loads(data_str)
                except Exception:
                    continue
                delta = (chunk_obj.get("choices") or [{}])[0].get("delta") or {}
                if delta.get("tool_calls"):
                    tool_acc.feed(delta.get("tool_calls"))
                    continue
                piece = delta.get("content") or ""
                if not piece or tool_acc:
                    continue
                content_parts.append(piece)
                assistant_tokens.append(piece)
                for sentence in chunker.feed(piece):
                    await sentence_queue.put(sentence)
            if not tool_acc:
                remaining = chunker.flush()
                if remaining:
                    await sentence_queue.put(remaining)
        return "".join(content_parts), tool_acc.finished()

    async def _tts_worker(self, sentence_queue: asyncio.Queue[Optional[str]]) -> None:
        """Synthesize sentences sequentially to maintain contiguous audio ordering."""
        while True:
            sentence = await sentence_queue.get()
            if sentence is None:
                sentence_queue.task_done()
                break
            try:
                await self._stream_tts_sentence(sentence)
            except asyncio.CancelledError:
                sentence_queue.task_done()
                raise
            except Exception as e:
                logger.error("Error synthesizing sentence %r: %s", sentence, e)
            finally:
                sentence_queue.task_done()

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

    def _tts_headers(self, *, sse: bool = False) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        tts_key = os.environ.get("REACHY_TTS_NETWORK_KEY") or os.environ.get("LOCAL_TTS_KEY")
        if tts_key:
            headers["Authorization"] = f"Bearer {tts_key}"
        if sse:
            headers["Accept"] = "text/event-stream"
        return headers

    def _tts_instructions(self) -> str | None:
        return (
            os.environ.get("REACHY_TTS_NETWORK_INSTRUCTIONS")
            or os.environ.get("LOCAL_TTS_INSTRUCTIONS")
            or None
        )

    def _tts_payload(self, sentence: str, *, stream: bool) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self._tts_model,
            "input": sentence,
        }
        options: dict[str, Any] = {}
        instructions = self._tts_instructions()
        if instructions:
            payload["instructions"] = instructions
            options["instruction"] = instructions
        if stream:
            stream_format = (os.environ.get("LOCAL_TTS_STREAM_FORMAT") or "audio").strip() or "audio"
            payload["stream"] = True
            payload["stream_format"] = stream_format
            payload["response_format"] = "pcm"
            options["stream_frames_per_event"] = (
                os.environ.get("LOCAL_TTS_STREAM_FRAMES") or "16"
            )
        else:
            payload["response_format"] = "wav"
        if options:
            payload["options"] = options
        return payload

    async def _stream_tts_sentence(self, sentence: str) -> None:
        """Stream sentence to Breeze TTS and push PCM frames into the output queue.

        Prefers audio.cpp streaming PCM (``stream_format=audio``) or SSE
        ``speech.audio.delta`` events. Falls back to a complete WAV if the
        hub instance is offline-only or the streaming request fails.
        """
        if not sentence or not sentence.strip():
            return
        sentence = sentence.strip()
        logger.info("Local pipeline TTS synthesizing: %r", sentence)

        prefer_stream = os.environ.get("LOCAL_TTS_STREAM", "1") != "0"
        if prefer_stream:
            try:
                await self._tts_request_and_emit(self._tts_payload(sentence, stream=True))
                return
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning("Breeze streaming failed (%s); falling back to WAV", e)
        await self._tts_request_and_emit(self._tts_payload(sentence, stream=False))

    async def _tts_request_and_emit(self, payload: dict[str, Any]) -> None:
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
            )
        sse = str(payload.get("stream_format") or "").lower() == "sse"
        headers = self._tts_headers(sse=sse)
        timeout = httpx.Timeout(connect=5.0, read=60.0, write=10.0, pool=10.0)
        async with self._http_client.stream(
            "POST", self._tts_url, headers=headers, json=payload, timeout=timeout
        ) as response:
            headers_map = getattr(response, "headers", None) or {}
            ctype = (headers_map.get("content-type") or "").lower()
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"TTS request failed ({response.status_code}): "
                    f"{err_body.decode('utf-8', 'replace')[:200]}"
                )
            if "event-stream" in ctype:
                await self._consume_sse_audio(response)
            else:
                await self._consume_binary_audio(response, ctype)

    async def _consume_binary_audio(self, response: Any, ctype: str) -> None:
        raw = bytearray()
        mode: str | None = None
        header_done = False
        sample_rate = self.SAMPLE_RATE
        emitted = 0
        async for chunk in response.aiter_bytes():
            if not chunk:
                continue
            raw.extend(chunk)
            if mode is None:
                if len(raw) < 4:
                    continue
                if raw.startswith(b"{") or raw.lstrip().startswith(b'{"error"'):
                    raise RuntimeError(raw[:200].decode("utf-8", "replace"))
                if raw.startswith(b"RIFF") or "wav" in ctype:
                    mode = "wav"
                else:
                    mode = "pcm"
                    header_done = True
            if mode == "wav" and not header_done:
                done, sr = _try_strip_wav_header(raw)
                if not done:
                    continue
                if sr:
                    sample_rate = sr
                header_done = True
            emitted += await self._flush_pcm_buffer(raw, sample_rate)
        if emitted == 0:
            raise RuntimeError("TTS stream produced no audio")

    async def _consume_sse_audio(self, response: Any) -> None:
        sample_rate = self.SAMPLE_RATE
        emitted = 0
        async for line in response.aiter_lines():
            if not line or line.startswith(":"):
                continue
            if not line.startswith("data:"):
                continue
            data_str = line[5:].strip()
            if data_str == "[DONE]":
                break
            try:
                obj = json.loads(data_str)
            except Exception:
                continue
            typ = obj.get("type")
            err = obj.get("error")
            if typ == "error" or err:
                if isinstance(err, dict):
                    msg = str(err.get("message") or err)
                else:
                    msg = str(err or data_str)
                raise RuntimeError(f"TTS SSE error: {msg[:200]}")
            b64 = obj.get("audio") or obj.get("delta") or ""
            if typ in ("speech.audio.delta", "audio.delta") or (b64 and typ not in ("speech.audio.done", "audio.done")):
                if not b64:
                    continue
                try:
                    pcm = base64.b64decode(b64)
                except Exception:
                    continue
                emitted += await self._emit_pcm_bytes(pcm, sample_rate)
            if typ in ("speech.audio.done", "audio.done"):
                break
        if emitted == 0:
            raise RuntimeError("TTS SSE stream produced no audio")

    async def _flush_pcm_buffer(self, buf: bytearray, sample_rate: int) -> int:
        n_samples = len(buf) // 2
        if n_samples <= 0:
            return 0
        pcm_bytes = bytes(buf[: n_samples * 2])
        del buf[: n_samples * 2]
        return await self._emit_pcm_bytes(pcm_bytes, sample_rate)

    async def _emit_pcm_bytes(self, pcm_bytes: bytes, sample_rate: int) -> int:
        if len(pcm_bytes) < 2:
            return 0
        n_samples = len(pcm_bytes) // 2
        pcm_chunk = np.frombuffer(pcm_bytes[: n_samples * 2], dtype=np.int16).reshape(1, -1)
        await self._emit_pcm_array(pcm_chunk, sample_rate)
        return n_samples

    async def _emit_pcm_array(self, pcm_chunk: NDArray[np.int16], sample_rate: int) -> None:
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
        mark_conversation_activity()
        await self.output_queue.put((sample_rate, pcm_chunk))

    async def inject_text(self, role: str, text: str) -> None:
        """Inject user or system text directly into the conversation session."""
        logger.info("Local pipeline: inject_text called (role=%s, text=%r)", role, text)
        mark_conversation_activity()
        if role == "user":
            await self.output_queue.put(AdditionalOutputs({"role": "user", "content": text}))
            self.conversation_history.append({"role": "user", "content": text})
            if self._current_turn_task and not self._current_turn_task.done():
                self._current_turn_task.cancel()
                self._drain_output_queue()
                if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
                    try:
                        self.deps.head_wobbler.reset()
                    except Exception:
                        pass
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
        logger.info("Local pipeline changed voice to: %s (model=%s)", voice, self._tts_model)
        return f"Voice changed to {voice}."
