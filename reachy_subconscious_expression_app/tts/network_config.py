"""One source of truth for the network (Breeze / OpenAI-compatible) TTS
model name and speech URL (issue #56, C9).

Before this, each caller had its own idea:

* the local pipeline mapped only ``breeze-tts``/``breeze_tts`` to ``breeze``,
  so a robot ``.env`` still carrying ``REACHY_TTS_NETWORK_MODEL=breeze-stream``
  (an older convention) 404'd on every chat sentence;
* ``NetworkTTSEngine`` defaulted to ``tts-1`` and appended ``/v1`` to the base
  URL, while the pipeline appended only ``/audio/speech``. The same base URL
  worked for announcements and 404'd in chat, or the reverse.
"""

from __future__ import annotations

import base64
import os
from pathlib import Path

DEFAULT_TTS_MODEL = "breeze"
DEFAULT_TTS_VOICE = "alloy"
DEFAULT_TTS_SEED = 7

MODEL_ENV = "REACHY_TTS_NETWORK_MODEL"
LOCAL_MODEL_ENV = "LOCAL_TTS_MODEL"
VOICE_ENV = "REACHY_TTS_NETWORK_VOICE"
SEED_ENV = "REACHY_TTS_NETWORK_SEED"
REF_WAV_ENV = "REACHY_TTS_NETWORK_REFERENCE_WAV"
REF_TEXT_ENV = "REACHY_TTS_NETWORK_REFERENCE_TEXT"
_REF_MAX_BYTES = 1_500_000

# Aliases the Breeze hub does not serve; they all mean the one Breeze model.
_BREEZE_ALIASES = frozenset({
    "breeze", "breeze-tts", "breeze_tts", "breeze-stream", "breeze_stream",
    "breeze-streaming", "breeze_streaming",
})


def normalize_tts_model(name: str | None) -> str:
    """Canonical model id: empty → ``breeze``; Breeze aliases → ``breeze``;
    anything else (e.g. ``tts-1`` on a real OpenAI endpoint) unchanged."""
    v = (name or "").strip()
    if not v:
        return DEFAULT_TTS_MODEL
    if v.lower() in _BREEZE_ALIASES:
        return DEFAULT_TTS_MODEL
    return v


def speech_url(base: str | None) -> str:
    """Full ``…/v1/audio/speech`` URL from any of the accepted spellings:

    * ``http://host:port``                    → ``http://host:port/v1/audio/speech``
    * ``http://host:port/v1``                 → ``http://host:port/v1/audio/speech``
    * ``http://host:port/v1/audio/speech``    → unchanged

    Returns '' when ``base`` is empty (caller decides what unset means).
    """
    u = (base or "").strip().rstrip("/")
    if not u:
        return ""
    if u.endswith("/audio/speech"):
        return u
    if u.endswith("/v1"):
        return u + "/audio/speech"
    return u + "/v1/audio/speech"


def configured_tts_model() -> str:
    """Hub model: ``REACHY_TTS_NETWORK_MODEL`` then ``LOCAL_TTS_MODEL``."""
    v = (
        os.environ.get(MODEL_ENV)
        or os.environ.get(LOCAL_MODEL_ENV)
        or ""
    ).strip()
    return normalize_tts_model(v)


def network_voice() -> str:
    """Pinned Breeze / OpenAI-compat voice. One knob for chat + announce."""
    v = (os.environ.get(VOICE_ENV) or DEFAULT_TTS_VOICE).strip()
    return v or DEFAULT_TTS_VOICE


def network_seed() -> int:
    """Fixed seed so each sentence chunk keeps the same Breeze speaker."""
    raw = (os.environ.get(SEED_ENV) or "").strip()
    try:
        n = int(raw) if raw else DEFAULT_TTS_SEED
    except (TypeError, ValueError):
        n = DEFAULT_TTS_SEED
    return n


def network_reference() -> tuple[str | None, str | None]:
    """Optional reference clip (base64) + transcript. Paths stay in env only."""
    path = (os.environ.get(REF_WAV_ENV) or "").strip()
    text = (os.environ.get(REF_TEXT_ENV) or "").strip() or None
    audio = None
    if path:
        try:
            raw = Path(path).read_bytes()
        except OSError:
            raw = b""
        if (
            raw
            and len(raw) <= _REF_MAX_BYTES
            and raw[:4] == b"RIFF"
            and len(raw) >= 12
            and raw[8:12] == b"WAVE"
        ):
            audio = base64.b64encode(raw).decode("ascii")
    return audio, text


def hub_voice_fields() -> dict[str, object]:
    """Fields every hub (Breeze) request must carry for a consistent voice."""
    fields: dict[str, object] = {
        "voice": network_voice(),
        "seed": network_seed(),
    }
    audio, text = network_reference()
    if audio:
        fields["reference_audio"] = audio
    if text:
        fields["reference_text"] = text
    return fields
