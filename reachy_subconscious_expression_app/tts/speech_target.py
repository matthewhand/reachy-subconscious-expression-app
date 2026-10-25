"""Where a chat sentence gets synthesised: audio.cpp-hub or openai-f5-tts.

``LocalPipelineHandler`` asks :func:`speech_targets` for an ordered list of
:class:`SpeechTarget` per sentence. The first is the one the live wake-word's
pipeline asked for; a second (the robot-wide audio.cpp-hub target) follows when
the first is an F5 target, so a switched-off gaming PC degrades to the hub voice
instead of silence.

Env (F5 only; the hub keeps its existing ``LOCAL_TTS_*`` / ``REACHY_TTS_NETWORK_*``):

  REACHY_F5_TTS_URL    base URL; unset = F5 skipped (hub fallback only)
  REACHY_F5_TTS_KEY    bearer key (the F5 container's ``API_KEY``)
  REACHY_F5_TTS_VOICE  default voice when the pipeline sets no ``tts_voice``
  REACHY_F5_TTS_SPEED  optional float, default 1.0
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

log = logging.getLogger("speech_target")

from ..wakewords.pipeline_map import TTS_F5, WakePipeline

DEFAULT_F5_VOICE = "Emilia"
# openai-f5-tts /v1/audio/speech/stream emits int16 mono PCM at this rate and
# also says so in ``X-Sample-Rate``; the header wins when present.
F5_STREAM_RATE = 16000
# First-byte budget for F5: the server loads the voice checkpoint (and may
# Whisper-transcribe its reference clip) on the first request for a voice.
F5_FIRST_BYTE_TIMEOUT_S = 75.0
# After an F5 failure, skip F5 for this long so a powered-off PC costs one
# connect timeout, not one per sentence.
F5_COOLDOWN_S = 60.0


@dataclass(frozen=True)
class SpeechTarget:
    provider: str                 # "audiocpp" | "f5"
    url: str
    key: str | None = None
    model: str | None = None      # audiocpp: hub model name
    voice: str | None = None      # hub + f5: speaker / checkpoint
    seed: int | None = None       # hub: fixed Breeze speaker seed
    speed: float | None = None    # f5 only
    sample_rate: int | None = None  # rate of bare PCM when no header says
    first_byte_timeout_s: float = 30.0  # F5 may be cold-loading a checkpoint

    def __repr__(self) -> str:
        key = "<redacted>" if self.key else None
        return (
            f"SpeechTarget(provider={self.provider!r}, url={self.url!r}, "
            f"key={key!r}, model={self.model!r}, voice={self.voice!r}, "
            f"seed={self.seed!r}, speed={self.speed!r}, "
            f"sample_rate={self.sample_rate!r}, "
            f"first_byte_timeout_s={self.first_byte_timeout_s!r})"
        )

    def headers(self) -> dict[str, str]:
        h = {"Content-Type": "application/json"}
        if self.key:
            h["Authorization"] = f"Bearer {self.key}"
        return h

    def payload(self, sentence: str, instructions: str | None = None) -> dict[str, Any]:
        from .speech_text import prepare_speech_text
        # Already-clean sentences must not wipe the emoji side channel.
        sentence = prepare_speech_text(sentence, publish=False)
        if self.provider == TTS_F5:
            body: dict[str, Any] = {"input": sentence, "voice": self.voice}
            if self.speed:
                body["speed"] = self.speed
            return body
        from .network_config import hub_voice_fields
        pin = hub_voice_fields()
        body = {"model": self.model, "input": sentence}
        body["voice"] = self.voice or pin["voice"]
        body["seed"] = self.seed if self.seed is not None else pin["seed"]
        if pin.get("reference_audio"):
            body["reference_audio"] = pin["reference_audio"]
        if pin.get("reference_text"):
            body["reference_text"] = pin["reference_text"]
        if instructions:
            body["instructions"] = instructions
        return body


def f5_url() -> str:
    """Configured F5 base URL, or empty when the feature is unset."""
    return (os.environ.get("REACHY_F5_TTS_URL") or "").strip()


def f5_stream_url(base: str | None) -> str:
    """``…/v1/audio/speech/stream`` from a bare host URL, ``/v1`` URL or full URL.

    Empty input (and an unset ``REACHY_F5_TTS_URL``) returns ``""`` so the
    caller can skip F5 instead of hitting a hard-coded LAN host.
    """
    u = (base if base is not None else f5_url()).strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/audio/speech/stream"):
        return u
    if u.endswith("/audio/speech"):
        return u + "/stream"
    if u.endswith("/v1"):
        return u + "/audio/speech/stream"
    return u + "/v1/audio/speech/stream"


def f5_target(pipeline: WakePipeline) -> SpeechTarget:
    speed = None
    raw = (os.environ.get("REACHY_F5_TTS_SPEED") or "").strip()
    if raw:
        try:
            speed = float(raw)
        except ValueError:
            speed = None
    url = f5_stream_url(os.environ.get("REACHY_F5_TTS_URL"))
    if not url:
        log.info("REACHY_F5_TTS_URL not configured; skip F5")
        return SpeechTarget(provider=TTS_F5, url="")
    return SpeechTarget(
        provider=TTS_F5,
        url=url,
        key=(os.environ.get("REACHY_F5_TTS_KEY") or "").strip() or None,
        voice=(pipeline.tts_voice
               or (os.environ.get("REACHY_F5_TTS_VOICE") or "").strip()
               or DEFAULT_F5_VOICE),
        speed=speed,
        sample_rate=F5_STREAM_RATE,
        first_byte_timeout_s=F5_FIRST_BYTE_TIMEOUT_S,
    )


@dataclass
class F5Health:
    """Tiny circuit breaker shared by one handler."""

    down_until: float = 0.0
    last_error: str = ""
    _now: Any = field(default=time.monotonic, repr=False)

    def available(self) -> bool:
        return self._now() >= self.down_until

    def failed(self, why: str) -> None:
        self.down_until = self._now() + F5_COOLDOWN_S
        self.last_error = why

    def ok(self) -> None:
        self.down_until = 0.0
        self.last_error = ""


def speech_targets(
    pipeline: WakePipeline,
    default: SpeechTarget,
    f5_health: F5Health | None = None,
) -> list[SpeechTarget]:
    """Ordered targets for one sentence. ``default`` is the robot-wide hub
    target the handler was built with. Never empty."""
    if pipeline.tts == TTS_F5:
        if f5_health is not None and not f5_health.available():
            return [default]
        target = f5_target(pipeline)
        if not target.url:
            return [default]
        return [target, default]
    if pipeline.tts_model:
        from ..tts.network_config import normalize_tts_model
        return [SpeechTarget(
            provider=default.provider,
            url=default.url,
            key=default.key,
            model=normalize_tts_model(pipeline.tts_model),
            voice=default.voice,
            seed=default.seed,
            sample_rate=default.sample_rate,
        )]
    return [default]
