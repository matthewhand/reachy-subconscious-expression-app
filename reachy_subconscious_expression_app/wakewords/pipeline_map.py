"""Per-wake-word voice PIPELINE map.

Third axis for wake-words, after the persona (``identity.personas``) and the
session MODE (``wakewords.mode_map``): *which voice pipeline answers*.

One robot, several "agents". Each wake-word (and therefore each persona --
persona ids are the wake-word ids) can carry its own pipeline::

    {
      "okay_nabu": {"conversation": "local", "tts": "audiocpp"},
      "alexa":     {"conversation": "local", "tts": "f5", "tts_voice": "Emilia"},
      "hey_mycroft": {"conversation": "openai", "realtime_model": "gpt-realtime-mini"}
    }

Fields (all optional; absent => inherit the robot-wide setting):

  conversation    ``local``  -- Whisper + LiteLLM + streaming TTS (LocalPipelineHandler)
                  ``openai`` -- OpenAI Realtime (speech-to-speech, bills OpenAI)
  tts             ``audiocpp`` -- audio.cpp-hub /v1/audio/speech (Breeze, ...)
                  ``f5``       -- openai-f5-tts /v1/audio/speech/stream
                  Only used by ``conversation: local``; OpenAI Realtime speaks
                  with its own voice.
  tts_model       audio.cpp-hub model name (``tts: audiocpp`` only)
  tts_voice       F5 voice = checkpoint folder name (``tts: f5`` only)
  realtime_model  OpenAI realtime model id (``conversation: openai`` only)

Storage: ``~/.local/state/reachy/wake-pipelines.json`` (``REACHY_WAKE_PIPELINE_FILE``
overrides, same conventions as ``mode_map``). Hand-editable, read FORGIVINGLY:
a typo drops that field with a WARN and never breaks a wake. The file is read at
call time (mtime-cached), so an edit applies on the next sentence / session
with no restart.

The OpenAI Realtime key is NOT stored here. It lives in ``REACHY_OPENAI_REALTIME_KEY``
(deliberately not ``OPENAI_API_KEY``: on this robot that name is the LAN LiteLLM
proxy key and must never be sent to api.openai.com).
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from ..core.state_paths import persistent_path as _persistent_path
from .mode_map import normalize_wake_model

log = logging.getLogger("wake-pipeline-map")

ENV_FILE = "REACHY_WAKE_PIPELINE_FILE"
BASENAME = "wake-pipelines.json"

CONVERSATION_LOCAL = "local"
CONVERSATION_OPENAI = "openai"
CONVERSATIONS: tuple[str, ...] = (CONVERSATION_LOCAL, CONVERSATION_OPENAI)

TTS_AUDIOCPP = "audiocpp"
TTS_F5 = "f5"
TTS_PROVIDERS: tuple[str, ...] = (TTS_AUDIOCPP, TTS_F5)

_STR_FIELDS = ("tts_model", "tts_voice", "realtime_model")

WAKEWORD_VOICE_MODES_ENV = "REACHY_WAKEWORD_VOICE_MODES"
VOICE_MODES = ("local", "auto", "pipecat_fast", "diarize", "haru")


@dataclass(frozen=True)
class WakePipeline:
    """The resolved pipeline for one wake-word. ``None`` = inherit global."""

    conversation: str | None = None
    tts: str | None = None
    tts_model: str | None = None
    tts_voice: str | None = None
    realtime_model: str | None = None

    def is_default(self) -> bool:
        return self == WakePipeline()


def pipeline_file() -> Path:
    """Resolve the store path at call time (env override > XDG state dir)."""
    return _persistent_path(ENV_FILE, BASENAME)


_cache_lock = threading.Lock()
_cache: tuple[str, float, int, dict[str, WakePipeline]] | None = None


def _parse_entry(model: str, raw: object) -> WakePipeline | None:
    if not isinstance(raw, dict):
        log.warning("pipeline-map: %r is not an object -- dropping", model)
        return None
    fields: dict[str, str] = {}
    conv = raw.get("conversation")
    if conv is not None:
        conv = str(conv).strip().lower()
        if conv in CONVERSATIONS:
            fields["conversation"] = conv
        else:
            log.warning("pipeline-map: %r has unknown conversation %r "
                        "(valid: %s) -- ignoring field", model, conv,
                        list(CONVERSATIONS))
    tts = raw.get("tts")
    if tts is not None:
        tts = str(tts).strip().lower()
        if tts in TTS_PROVIDERS:
            fields["tts"] = tts
        else:
            log.warning("pipeline-map: %r has unknown tts %r (valid: %s) "
                        "-- ignoring field", model, tts, list(TTS_PROVIDERS))
    for name in _STR_FIELDS:
        v = raw.get(name)
        if v is None:
            continue
        v = str(v).strip()
        if v:
            fields[name] = v
    for k in raw:
        if k not in ("conversation", "tts", *_STR_FIELDS):
            log.warning("pipeline-map: %r has unknown field %r -- ignoring",
                        model, k)
    return WakePipeline(**fields)


def _load() -> dict[str, WakePipeline]:
    """Parsed ``{normalised wake id: WakePipeline}`` ({} when absent/corrupt)."""
    global _cache
    p = pipeline_file()
    try:
        st = p.stat()
    except OSError:
        return {}
    key = (str(p), st.st_mtime, st.st_size)
    with _cache_lock:
        if _cache is not None and _cache[:3] == key:
            return _cache[3]
    out: dict[str, WakePipeline] = {}
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(doc, dict):
            log.warning("%s is not a JSON object -- ignoring", p)
            doc = {}
        for model, raw in doc.items():
            entry = _parse_entry(str(model), raw)
            if entry is not None and not entry.is_default():
                out[normalize_wake_model(str(model))] = entry
    except Exception:
        log.warning("%s unreadable -- ignoring", p, exc_info=True)
        out = {}
    with _cache_lock:
        _cache = (key[0], key[1], key[2], out)
    return out


def parse_wakeword_voice_modes(raw: str | None) -> dict[str, str]:
    """``okay_nabu:pipecat_fast,alexa:local`` → ``{wake id: mode}``.

    Empty / unset is no override (current robot-wide ``voice_mode``).
    Unknown modes are dropped. No keyword matching.
    """
    text = (raw or "").strip()
    if not text:
        return {}
    out: dict[str, str] = {}
    for part in text.split(","):
        item = part.strip()
        if not item:
            continue
        if ":" not in item:
            log.warning("wakeword-voice-modes: %r has no mode — ignoring", item)
            continue
        wake, mode = item.split(":", 1)
        wake = normalize_wake_model(wake.strip())
        mode = mode.strip().lower()
        if mode not in VOICE_MODES:
            log.warning(
                "wakeword-voice-modes: %r has unknown voice_mode %r "
                "(valid: %s) — ignoring",
                wake, mode, list(VOICE_MODES),
            )
            continue
        if wake:
            out[wake] = mode
    return out


def wakeword_voice_modes() -> dict[str, str]:
    return parse_wakeword_voice_modes(os.environ.get(WAKEWORD_VOICE_MODES_ENV))


def voice_mode_for(model: str | None) -> str | None:
    """Per-wake ``voice_mode``, or ``None`` to inherit the global setting."""
    if not model:
        return None
    try:
        return wakeword_voice_modes().get(normalize_wake_model(model))
    except Exception:
        log.debug("voice_mode_for(%r) failed", model, exc_info=True)
        return None


def pipeline_for(model: str | None) -> WakePipeline:
    """The pipeline for a wake model / persona id. Never raises; unknown or
    unconfigured => the all-``None`` default (inherit the robot-wide setup)."""
    if not model:
        return WakePipeline()
    try:
        return _load().get(normalize_wake_model(model), WakePipeline())
    except Exception:
        log.exception("pipeline_for(%r) failed -- using defaults", model)
        return WakePipeline()


def current_pipeline() -> WakePipeline:
    """Pipeline of the LIVE persona (persona id == wake-word id).

    The persona is switched by the guardian on every wake-word before the
    conversation session starts, so this follows whichever agent was summoned.
    Never raises.
    """
    try:
        from ..identity.personas import current_persona
        p = current_persona()
        return pipeline_for(getattr(p, "id", None))
    except Exception:
        log.debug("current_pipeline: persona lookup failed", exc_info=True)
        return WakePipeline()


def effective_pipelines() -> dict[str, WakePipeline]:
    """Every configured ``{wake id: WakePipeline}`` (for UI / diagnostics)."""
    return dict(_load())


def realtime_key() -> str | None:
    """The OpenAI Realtime key (``REACHY_OPENAI_REALTIME_KEY``), or None.

    Never falls back to ``OPENAI_API_KEY`` (the LiteLLM proxy key).
    """
    k = (os.environ.get("REACHY_OPENAI_REALTIME_KEY") or "").strip()
    return k or None
