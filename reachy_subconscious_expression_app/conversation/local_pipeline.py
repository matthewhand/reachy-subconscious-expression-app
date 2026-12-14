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
import logging
import os
import time
from typing import Any, Callable, Optional

from fastrtc import AdditionalOutputs
import httpx
import numpy as np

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
from ..tts.speech_target import (  # noqa: F401
    F5Health,
    SpeechTarget,
    speech_targets,
)
from ..tts.speech_text import (  # noqa: F401
    SpeechTextSanitizer,
    looks_like_json_blob,
    prepare_speech_text,
)
from ..wakewords import pipeline_map  # noqa: F401


def mark_conversation_activity() -> None:
    """Best-effort conversation activity stamp without module-load coupling to conscious."""
    try:
        from ..conscious.conv_activity import mark_conversation_activity as _mark
    except Exception:
        return
    _mark()

try:
    import webrtcvad
except ImportError:
    webrtcvad = None

from . import onboard_stt, remote_stt, turn_lifecycle  # noqa: F401
from .barge_policy import CANDIDATE, SKIP, BargeConfig, BargePolicy, UtteranceStats, read_ambient
from .llm_circuit import MOMENT_LINE, get_circuit, http_backoff_s  # noqa: F401
from .transcript_hygiene import (  # noqa: F401
    is_noise_or_filler_transcript,
    is_speakable_tts_text,
)

try:
    from ..core import barge_signal
except Exception:  # pragma: no cover - keeps the pipeline importable standalone
    barge_signal = None  # type: ignore[assignment]

logger = logging.getLogger(__name__)

from .local_connection import (  # noqa: F401
    _LocalConnection,
    _LocalConnectionConversation,
    _LocalConnectionItem,
    _LocalConnectionResponse,
)
from .turn_latency import (  # noqa: F401
    SentenceChunker,
    TurnLatency,
    _ms,
    _obs_bump,
)

from .llm_helpers import (  # noqa: F401
    _DEFAULT_FIRST_CONTENT_S,
    _DEFAULT_FOLLOWUP_DEADLINE_S,
    _DEFAULT_STREAM_DEADLINE_S,
    _PCM_RATES,
    _SENSITIVE_ARG_KEYS,
    _SLEEP_TOOL_NAMES,
    DEFAULT_PIPECAT_MAX_DROPS,
    FALLBACK_SLEEP_LINE,
    FALLBACK_THINKING_LINE,
    FALLBACK_TOOL_LINE,
    LlmStreamDeadline,
    PIPECAT_MAX_DROPS_ENV,
    PIPECAT_SILENCE_PEAK,
    _LlmHttpRetry,
    _env_seconds,
    _fmt_sse_t,
    _header_get,
    _llm_retry_from_response,
    _openai_function_tool,
    _parse_retry_after,
    _pcm16_audible,
    _pipecat_max_drops_per_chat,
    _preview_transcript,
    _try_strip_wav_header,
    aclose_sse,
    finished_tool_calls,
    installed_chat_tools,
    is_last_model_try,
    llm_connect_timeout_s,
    llm_first_content_s,
    llm_followup_deadline_s,
    llm_httpx_timeout,
    llm_stream_deadline_s,
    merge_tool_call_delta,
    normalize_tts_text,
    redact_tool_args,
)
from .llm_streaming import _LlmStreamingMixin
from .stt_client import _SttClientMixin
from .tts_streaming import (  # noqa: F401
    _PLAYBACK_SLACK_S,
    _PLAYBACK_WAIT_CAP_S,
    _TtsStreamingMixin,
)


class LocalPipelineHandler(
    _SttClientMixin,
    _LlmStreamingMixin,
    _TtsStreamingMixin,
    ConversationHandler,
):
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
