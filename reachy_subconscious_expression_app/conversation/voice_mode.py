"""Two distinct voice paths: local (default), Pipecat fast, diarize.

Selection is the ``voice_mode`` user setting and the ``set_voice_mode``
LLM tool (enum only). No transcript keyword matching.

Default is ``local`` — existing wake-word → local pipeline. The Pipecat
adapter stays off unless env enables it. Diarize mode fails visible when
the configured diarizer is down; it never swaps in ordinary STT.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Any

from ..core import user_settings

log = logging.getLogger("voice_mode")

SETTING_KEY = "voice_mode"
MODE_LOCAL = "local"
MODE_PIPECAT = "pipecat_fast"
MODE_DIARIZE = "diarize"
MODES = (MODE_LOCAL, MODE_PIPECAT, MODE_DIARIZE)
DEFAULT_MODE = MODE_LOCAL

ENABLE_ENV = "REACHY_PIPECAT_ENABLED"
URL_ENV = "REACHY_PIPECAT_URL"
TRANSPORT_ENV = "REACHY_PIPECAT_TRANSPORT"
DIARIZER_ENV = "REACHY_DIARIZER"

TRANSPORT_SMALLWEBRTC = "smallwebrtc"
TRANSPORT_WEBSOCKET = "websocket_protobuf"
TRANSPORTS = (TRANSPORT_SMALLWEBRTC, TRANSPORT_WEBSOCKET)
DEFAULT_TRANSPORT = TRANSPORT_SMALLWEBRTC
DIARIZERS = ("moss", "nemo")
DEFAULT_DIARIZER = "moss"

PIPECAT_FALLBACK_LINE = (
    "I can't use the fast voice path right now. "
    "I'll use the usual voice instead."
)
DIARIZE_UNAVAILABLE_LINE = (
    "Speaker-aware mode needs the diarization service, and it isn't "
    "available. I won't continue with ordinary transcription."
)


@dataclass(frozen=True)
class VoiceSession:
    mode: str
    path: str  # local | pipecat | diarize | blocked
    speak: str | None
    fail_closed: bool
    diarizer: str | None = None
    log: str = ""


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _truthy(name: str) -> bool:
    return _env(name).lower() in ("1", "true", "yes", "on")


_session_override: str | None = None


def clear_session_override() -> None:
    global _session_override
    _session_override = None


def current(*, wake_id: str | None = None) -> str:
    if _session_override in MODES:
        return _session_override
    wid = wake_id
    if wid is None:
        try:
            from ..identity.personas import current_persona
            wid = current_persona().id
        except Exception:
            wid = None
    if wid:
        try:
            from ..wakewords.pipeline_map import voice_mode_for
            mapped = voice_mode_for(wid)
            if mapped in MODES:
                return mapped
        except Exception:
            pass
    raw = user_settings.get(SETTING_KEY)
    if raw in MODES:
        return str(raw)
    return DEFAULT_MODE


def set_mode(value: Any) -> str:
    global _session_override
    v = user_settings.set_value(SETTING_KEY, value)
    _session_override = str(v)
    log.info("voice_mode=%s", v)
    return str(v)


def configured_diarizer() -> str:
    raw = _env(DIARIZER_ENV).lower()
    return raw if raw in DIARIZERS else DEFAULT_DIARIZER


def pipecat_url() -> str | None:
    raw = _env(URL_ENV)
    return raw or None


def pipecat_transport_name() -> str:
    raw = _env(TRANSPORT_ENV).lower()
    if raw in ("webrtc", "smallwebrtc", "small-webrtc", "small_webrtc"):
        return TRANSPORT_SMALLWEBRTC
    if raw == TRANSPORT_WEBSOCKET:
        return TRANSPORT_WEBSOCKET
    return DEFAULT_TRANSPORT


def pipecat_enabled() -> bool:
    """May the SmallWebRTC adapter run? Env flag + URL + processing_scope.

    Under ``lan`` / ``device``, a LAN Pipecat URL is still cloud egress
    unless ``REACHY_PIPECAT_LAN_ONLY`` is set (the live runner's LLM
    can be a cloud model). ``allows_url("pipecat", …)`` enforces that.
    """
    if not _truthy(ENABLE_ENV):
        return False
    url = pipecat_url()
    if not url:
        return False
    try:
        from ..core.processing_scope import allows_url
        return bool(allows_url("pipecat", url))
    except Exception:
        return False


def resolve_session(
    *,
    diarizer_available: bool | None = None,
    diarizer_name: str | None = None,
    wake_id: str | None = None,
) -> VoiceSession:
    """Which path this conversation should take. Never keyword-matches."""
    mode = current(wake_id=wake_id)
    if mode == MODE_LOCAL:
        return VoiceSession(
            mode=mode, path="local", speak=None, fail_closed=False,
            log="default local pipeline",
        )
    if mode == MODE_PIPECAT:
        if pipecat_enabled():
            return VoiceSession(
                mode=mode, path="pipecat", speak=None, fail_closed=False,
                log="smallwebrtc",
            )
        try:
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import pipecat_lan_only
            if scope_now() in ("lan", "device") and not pipecat_lan_only():
                log.warning(
                    "voice_mode=pipecat_fast treated as cloud egress under "
                    "%s — falling back to local (set "
                    "REACHY_PIPECAT_ALLOW_CLOUD=1 to opt in to the cloud "
                    "LLM for testing; REACHY_PIPECAT_LAN_ONLY only after "
                    "verifying LAN-only models)",
                    scope_now(),
                )
            else:
                log.warning(
                    "voice_mode=pipecat_fast unavailable — falling back to local"
                )
        except Exception:
            log.warning(
                "voice_mode=pipecat_fast unavailable — falling back to local"
            )
        return VoiceSession(
            mode=mode, path="local", speak=PIPECAT_FALLBACK_LINE,
            fail_closed=False, log="pipecat unavailable",
        )
    if mode != MODE_DIARIZE:
        return VoiceSession(
            mode=mode, path="local", speak=None, fail_closed=False,
            log="unrecognised mode fallback",
        )
    name = diarizer_name or configured_diarizer()
    available = diarizer_available
    if available is None:
        try:
            from .diarizer import get_diarizer
            backend = get_diarizer()
            available = bool(backend.available())
            name = backend.name
        except Exception:
            available = False
    if available:
        return VoiceSession(
            mode=mode, path="diarize", speak=None, fail_closed=False,
            diarizer=name, log=f"diarizer={name}",
        )
    log.error(
        "voice_mode=diarize diarizer=%s unavailable — blocking ordinary STT",
        name,
    )
    return VoiceSession(
        mode=mode, path="blocked", speak=DIARIZE_UNAVAILABLE_LINE,
        fail_closed=True, diarizer=name, log=f"diarizer={name} down",
    )
