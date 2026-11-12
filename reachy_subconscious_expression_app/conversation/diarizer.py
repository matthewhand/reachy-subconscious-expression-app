"""Pluggable diarizer: MOSS batch (now) and NeMo streaming (when up).

``voice_mode=diarize`` uses exactly one configured backend
(``REACHY_DIARIZER=moss|nemo``). If that backend is down the mode speaks
and stops. It never falls back to Whisper / tiny.en / the other diarizer
/ the Pipecat runner.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Protocol

from . import moss_diarize
from . import voice_mode as vm

logger = logging.getLogger(__name__)


class DiarizerUnavailable(RuntimeError):
    """Configured diarizer cannot run. Speak ``say``; do not transcribe."""

    def __init__(self, name: str, reason: str = "") -> None:
        self.name = name
        self.reason = reason or "unavailable"
        self.say = vm.DIARIZE_UNAVAILABLE_LINE
        super().__init__(f"{name}: {self.reason}")


@dataclass
class DiarizeResult:
    text_for_llm: str
    raw: str
    backend: str
    segments: list[Any] = field(default_factory=list)


class Diarizer(Protocol):
    name: str

    def available(self) -> bool: ...

    async def diarize_wav(self, wav_bytes: bytes) -> DiarizeResult: ...


class MossBatchDiarizer:
    """Whole-utterance moss-diarize via the LAN LiteLLM proxy."""

    name = "moss"

    def available(self) -> bool:
        return moss_diarize.moss_available()

    async def diarize_wav(self, wav_bytes: bytes) -> DiarizeResult:
        if not self.available():
            raise DiarizerUnavailable(self.name, "no allowed moss endpoint")
        try:
            payload = await moss_diarize.transcribe_wav(wav_bytes)
        except DiarizerUnavailable:
            raise
        except Exception as exc:
            logger.error("moss-diarize failed: %s", exc)
            raise DiarizerUnavailable(self.name, str(exc)) from exc
        return DiarizeResult(
            text_for_llm=str(payload.get("text_for_llm") or ""),
            raw=str(payload.get("raw") or ""),
            backend="moss",
            segments=list(payload.get("segments") or []),
        )


class NemoStreamingDiarizer:
    """NeMo protobuf-WS sidecar. Streaming labels only — no batch WAV POST.

    ``available()`` is configuration + scope (discovery URL allowed). It
    does not wait for the live handshake; that would race conversation
    start. ``diarize_wav`` then reads the latest streamed final (the
    utterance was already teed). No live label → fail visible. Never
    POST the wav and never fall back to unlabeled STT.
    """

    name = "nemo"

    def available(self) -> bool:
        try:
            from . import live_diarize
            return bool(live_diarize.diarize_enabled())
        except Exception:
            return False

    async def diarize_wav(self, wav_bytes: bytes) -> DiarizeResult:
        if not self.available():
            raise DiarizerUnavailable(self.name, "discovery unset or scope blocked")
        try:
            from . import live_diarize
            client = live_diarize.get_client()
            if not client.ready:
                raise DiarizerUnavailable(self.name, "streaming client not ready")
            utt = client.latest_final()
        except DiarizerUnavailable:
            raise
        except Exception as exc:
            raise DiarizerUnavailable(self.name, str(exc)) from exc
        if utt is None or not getattr(utt, "final", False):
            raise DiarizerUnavailable(
                self.name,
                "no live speaker label yet; NeMo is streaming-only",
            )
        text = (getattr(utt, "text", None) or "").strip()
        if not text:
            raise DiarizerUnavailable(self.name, "live label had no text")
        speaker = getattr(utt, "speaker_id", None)
        labeled = f"Speaker {speaker}: {text}" if speaker is not None else text
        return DiarizeResult(
            text_for_llm=labeled,
            raw=text,
            backend="nemo",
            segments=[utt],
        )


def get_diarizer() -> Diarizer:
    name = vm.configured_diarizer()
    if name == "nemo":
        return NemoStreamingDiarizer()
    return MossBatchDiarizer()


def reset_for_tests() -> None:
    try:
        from . import live_diarize
        live_diarize.reset_for_tests()
    except Exception:
        pass
