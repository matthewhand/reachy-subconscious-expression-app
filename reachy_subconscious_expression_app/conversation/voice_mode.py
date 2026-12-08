"""Voice paths: local (default), Pipecat fast, diarize, Haru speech-to-speech.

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
MODE_AUTO = "auto"
MODE_DIARIZE = "diarize"
MODE_HARU = "haru"
MODES = (MODE_LOCAL, MODE_AUTO, MODE_PIPECAT, MODE_DIARIZE, MODE_HARU)
DEFAULT_MODE = MODE_LOCAL

ENABLE_ENV = "REACHY_PIPECAT_ENABLED"
URL_ENV = "REACHY_PIPECAT_URL"
TRANSPORT_ENV = "REACHY_PIPECAT_TRANSPORT"
DIARIZER_ENV = "REACHY_DIARIZER"
FALLBACK_ENV = "REACHY_PIPECAT_FALLBACK"
HARU_ENABLE_ENV = "REACHY_HARU_ENABLED"
HARU_URL_ENV = "REACHY_HARU_URL"

TRANSPORT_SMALLWEBRTC = "smallwebrtc"
TRANSPORT_WEBSOCKET = "websocket_protobuf"
TRANSPORTS = (TRANSPORT_SMALLWEBRTC, TRANSPORT_WEBSOCKET)
DEFAULT_TRANSPORT = TRANSPORT_SMALLWEBRTC
DIARIZERS = ("moss", "nemo")
DEFAULT_DIARIZER = "moss"

FALLBACK_NONE = "none"
FALLBACK_LOCAL = "local"
FALLBACKS = (FALLBACK_NONE, FALLBACK_LOCAL)
DEFAULT_FALLBACK = FALLBACK_NONE

PATH_LOCAL = "local"
PATH_PIPECAT = "pipecat"
PATH_DIARIZE = "diarize"
PATH_BLOCKED = "blocked"
PATH_PIPECAT_UNAVAILABLE = "pipecat_unavailable"
PATH_HARU = "haru"
PATH_HARU_UNAVAILABLE = "haru_unavailable"

PIPECAT_FALLBACK_LINE = (
    "I can't use the fast voice path right now. "
    "I'll use the usual voice instead."
)
PIPECAT_DROP_LINE = (
    "The fast voice path dropped. I'll go back to sleep."
)
DIARIZE_UNAVAILABLE_LINE = (
    "Speaker-aware mode needs the diarization service, and it isn't "
    "available. I won't continue with ordinary transcription."
)


@dataclass(frozen=True)
class VoiceSession:
    mode: str
    path: str  # local | pipecat | diarize | blocked | pipecat_unavailable
    speak: str | None
    fail_closed: bool
    diarizer: str | None = None
    log: str = ""


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def _truthy(name: str) -> bool:
    return _env(name).lower() in ("1", "true", "yes", "on")


_session_override: str | None = None
_last_voice_path: str | None = None


def clear_session_override() -> None:
    global _session_override
    _session_override = None


def clear_voice_path() -> None:
    global _last_voice_path
    _last_voice_path = None
    try:
        from ..core import live_contracts
        live_contracts.clear_voice_path()
    except Exception:
        pass


def record_voice_path(
    path: str | None, *, reason: str = "", pipeline_catalog: dict | None = None,
    pipeline_error: str | None = None,
    worker_status: str | None = None,
) -> None:
    global _last_voice_path
    _last_voice_path = path
    if not path:
        return
    try:
        from ..core import live_contracts
        diagnostics = {}
        if pipeline_catalog is not None:
            diagnostics["pipeline_catalog"] = pipeline_catalog
        if pipeline_error:
            diagnostics["pipeline_error"] = pipeline_error
        if worker_status:
            diagnostics["worker_status"] = worker_status
        live_contracts.write_voice_path(path, reason=reason, **diagnostics)
    except Exception:
        pass


def voice_path() -> str:
    """In-process path: last primed session, else the resolved config.

    The WebUI is a separate process and must read
    ``live_contracts.published_voice_path()`` instead.
    """
    if _last_voice_path:
        return _last_voice_path
    try:
        return resolve_session().path
    except Exception:
        return PATH_LOCAL


def current(*, wake_id: str | None = None) -> str:
    if _session_override in MODES:
        return _session_override
    raw = user_settings.get(SETTING_KEY)
    if raw == MODE_AUTO:
        return MODE_AUTO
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
    if raw in MODES:
        return str(raw)
    return DEFAULT_MODE


def set_mode(value: Any) -> str:
    global _session_override
    v = user_settings.set_value(SETTING_KEY, value)
    _session_override = str(v)
    clear_voice_path()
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


def pipecat_fallback() -> str:
    """How ``pipecat_fast`` behaves when the remote path is not ready.

    ``none`` (default, including unset) fails closed: no local STT/LLM/TTS
    and no spoken line. ``local`` is the optional spoken fallback.
    """
    raw = _env(FALLBACK_ENV).lower()
    return raw if raw in FALLBACKS else DEFAULT_FALLBACK


def unavailable_pipecat_session(
    reason: str = "pipecat unavailable", *, mode: str = MODE_PIPECAT,
    pipeline_error: str = "configuration",
) -> VoiceSession:
    """Session when ``pipecat_fast`` cannot run. Default is fail-closed."""
    if mode != MODE_AUTO and pipecat_fallback() == FALLBACK_LOCAL:
        log.warning(
            "voice_mode=pipecat_fast unavailable — falling back to local (%s)",
            reason,
        )
        session = VoiceSession(
            mode=mode, path=PATH_LOCAL, speak=PIPECAT_FALLBACK_LINE,
            fail_closed=False, log=reason,
        )
    else:
        log.error(
            "voice_mode=%s unavailable — %s (no fallback to local STT/LLM/TTS)",
            mode, reason,
        )
        session = VoiceSession(
            mode=mode, path=PATH_PIPECAT_UNAVAILABLE, speak=None,
            fail_closed=True, log=reason,
        )
    if mode == MODE_AUTO:
        record_voice_path(session.path, reason=reason, pipeline_error=pipeline_error)
    else:
        record_voice_path(session.path, reason=reason)
    return session


def request_sleep_after_pipecat_drop(*, reason: str) -> bool:
    """Leave a dead Pipecat chat via ``VERB_SLEEP`` so the wake word re-arms.

    Hang-up / ``terminate_conv`` leaves LISTENING with the wake word
    disarmed. Sleep is the recovery that arms wake again. Never swap in
    the local STT/LLM/TTS path.
    """
    log.error(
        "voice_mode=pipecat_fast drop — requesting sleep (%s); "
        "not falling back to local (REACHY_PIPECAT_FALLBACK=none)",
        reason,
    )
    try:
        from ..core import live_contracts
        return bool(live_contracts.write_guardian_request(
            live_contracts.VERB_SLEEP, arg="plain",
        ))
    except Exception:
        log.exception("voice_mode=pipecat_fast drop — sleep verb failed")
        return False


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


def haru_url() -> str | None:
    raw = _env(HARU_URL_ENV)
    return raw or None


def haru_enabled() -> bool:
    """May the Haru (speech.cpp ``/v1/dialogue``) client run?

    Env flag + a ``ws://`` / ``wss://`` URL + processing_scope. Haru is a
    LAN service, so ``device`` scope blocks it like any LAN resource.
    """
    if not _truthy(HARU_ENABLE_ENV):
        return False
    url = haru_url()
    if not url or not url.lower().startswith(("ws://", "wss://")):
        return False
    try:
        from ..core.processing_scope import allows_url
        return bool(allows_url("haru", url))
    except Exception:
        return False


def unavailable_haru_session(reason: str = "haru unavailable") -> VoiceSession:
    """Haru cannot run: fail closed (no local STT/LLM/TTS swap, no line)."""
    log.error("voice_mode=haru unavailable — %s (not using local STT/LLM/TTS)", reason)
    session = VoiceSession(
        mode=MODE_HARU, path=PATH_HARU_UNAVAILABLE, speak=None,
        fail_closed=True, log=reason,
    )
    record_voice_path(session.path, reason=reason)
    return session


def _pipecat_session(mode: str = MODE_PIPECAT) -> VoiceSession:
    """Pipecat availability and fail-closed policy shared by both selectors."""
    if pipecat_enabled():
        session = VoiceSession(
            mode=mode, path=PATH_PIPECAT, speak=None, fail_closed=False,
            log="smallwebrtc",
        )
        record_voice_path(session.path)
        return session
    reason = "pipecat unavailable"
    try:
        from ..core.processing_scope import current as scope_now
        from ..core.processing_scope import pipecat_lan_only
        if scope_now() in ("lan", "device") and not pipecat_lan_only():
            reason = (
                f"cloud egress under {scope_now()} "
                "(set REACHY_PIPECAT_ALLOW_CLOUD=1 to opt in; "
                "REACHY_PIPECAT_LAN_ONLY only after verifying LAN-only models)"
            )
        elif not _truthy(ENABLE_ENV) or not pipecat_url():
            reason = "adapter not enabled or REACHY_PIPECAT_URL unset"
    except Exception:
        reason = "pipecat unavailable"
    return unavailable_pipecat_session(reason, mode=mode)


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
    if mode in (MODE_PIPECAT, MODE_AUTO):
        return _pipecat_session(mode)

    if mode == MODE_HARU:
        if haru_enabled():
            session = VoiceSession(
                mode=mode, path=PATH_HARU, speak=None, fail_closed=False,
                log="speech.cpp dialogue",
            )
            record_voice_path(session.path)
            return session
        if not _truthy(HARU_ENABLE_ENV) or not haru_url():
            reason = "REACHY_HARU_ENABLED / REACHY_HARU_URL unset"
        else:
            reason = "REACHY_HARU_URL not ws(s):// or blocked by processing_scope"
        return unavailable_haru_session(reason)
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


def resolve_session_with_saved_profile(
    *, wake_id: str | None = None,
    diarizer_available: bool | None = None,
    diarizer_name: str | None = None,
) -> VoiceSession:
    """Resolve a session including a saved wake-word voice-profile pipeline.

    Only an explicit saved ``pipecat`` pipeline can change the default local
    path, and only when the existing Pipecat scope guard allows it. No paid
    fallback and no silent local swap when the adapter is unavailable.
    """
    session = resolve_session(
        wake_id=wake_id,
        diarizer_available=diarizer_available,
        diarizer_name=diarizer_name,
    )
    if session.mode != MODE_LOCAL or _session_override in MODES:
        return session
    try:
        ident = wake_id
        if ident is None:
            from ..identity.personas import current_persona
            ident = getattr(current_persona(), "id", None)
        from ..core import voice_profile as vp
        pipeline = vp.saved_wake_pipeline(ident)
    except Exception:
        log.debug("saved wake voice profile unavailable", exc_info=True)
        return session
    if pipeline != "pipecat":
        return session
    return _pipecat_session()
