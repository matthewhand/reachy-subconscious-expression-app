"""Remote STT knobs for the local conversation pipeline (issue #119).

Primary HTTP model is selectable (MOSS diarize on the robot, Whisper by
default). Fallback keeps the existing ``whisper`` / ``whisper-1`` loop.
LAN auth is ``LOCAL_STT_KEY`` only — never ``OPENAI_API_KEY``.

No hosts or secrets live here; the robot sets URLs and keys in env.
"""

from __future__ import annotations

import os
import re

MODEL_ENV = "LOCAL_STT_MODEL"
FALLBACK_MODEL_ENV = "LOCAL_STT_FALLBACK_MODEL"
PRIMARY_TIMEOUT_ENV = "LOCAL_STT_PRIMARY_TIMEOUT_S"
FALLBACK_TIMEOUT_ENV = "LOCAL_STT_FALLBACK_TIMEOUT_S"
LEGACY_TIMEOUT_ENV = "LOCAL_STT_REMOTE_TIMEOUT_S"
KEY_ENV = "LOCAL_STT_KEY"
NAME_ALIASES_ENV = "LOCAL_STT_NAME_ALIASES"
PRIMARY_LABEL_ENV = "LOCAL_STT_LABEL"
FALLBACK_LABEL_ENV = "LOCAL_STT_FALLBACK_LABEL"
ONBOARD_LABEL_ENV = "LOCAL_STT_ONBOARD_LABEL"

DEFAULT_MODEL = "whisper-1"
DEFAULT_FALLBACK_MODELS = ("whisper", "whisper-1")
DEFAULT_PRIMARY_TIMEOUT_S = 2.0
DEFAULT_FALLBACK_TIMEOUT_S = 5.0
DEFAULT_NAME_ALIASES = ("riki", "ricky", "reiki", "rikki")
DEFAULT_FALLBACK_LABEL = "Whisper"
DEFAULT_ONBOARD_LABEL = "onboard tiny.en"

_TS_TAG = re.compile(r"\[\d+(?:\.\d+)?\]")
_SPEAKER_TAG = re.compile(r"\[S\d+\]")
_WS = re.compile(r"\s+")


def remote_model() -> str:
    v = (os.environ.get(MODEL_ENV) or DEFAULT_MODEL).strip()
    return v or DEFAULT_MODEL


def fallback_models() -> tuple[str, ...]:
    raw = (os.environ.get(FALLBACK_MODEL_ENV) or "").strip()
    if not raw:
        return DEFAULT_FALLBACK_MODELS
    models = tuple(p.strip() for p in raw.split(",") if p.strip())
    return models or DEFAULT_FALLBACK_MODELS


def _clamp_timeout(raw: str | None, default: float) -> float:
    try:
        n = float(raw) if raw not in (None, "") else default
    except (TypeError, ValueError):
        n = default
    return max(0.3, min(n, 30.0))


def primary_timeout_s() -> float:
    """Seconds for the primary LAN STT POST.

    ``LOCAL_STT_PRIMARY_TIMEOUT_S`` wins; otherwise the legacy shared
    ``LOCAL_STT_REMOTE_TIMEOUT_S`` (default 2.0).
    """
    primary = os.environ.get(PRIMARY_TIMEOUT_ENV)
    if (primary or "").strip():
        return _clamp_timeout(primary, DEFAULT_PRIMARY_TIMEOUT_S)
    return _clamp_timeout(os.environ.get(LEGACY_TIMEOUT_ENV), DEFAULT_PRIMARY_TIMEOUT_S)


def fallback_timeout_s() -> float:
    """Seconds for each fallback LAN STT POST (default 5.0). Independent of primary."""
    return _clamp_timeout(os.environ.get(FALLBACK_TIMEOUT_ENV), DEFAULT_FALLBACK_TIMEOUT_S)


def lan_stt_headers() -> dict[str, str]:
    """Bearer for LAN STT. ``LOCAL_STT_KEY`` only — never ``OPENAI_API_KEY``."""
    key = (os.environ.get(KEY_ENV) or "").strip()
    if not key:
        return {}
    return {"Authorization": f"Bearer {key}"}


def strip_moss_tags(text: str) -> str:
    """Drop MOSS inline timestamps ``[0.07]`` and speaker tags ``[S01]``."""
    if not text:
        return ""
    out = _SPEAKER_TAG.sub(" ", _TS_TAG.sub(" ", text))
    return _WS.sub(" ", out).strip()


def name_aliases() -> tuple[str, ...]:
    raw = (os.environ.get(NAME_ALIASES_ENV) or "").strip()
    if not raw:
        return DEFAULT_NAME_ALIASES
    aliases = tuple(p.strip() for p in raw.split(",") if p.strip())
    return aliases or DEFAULT_NAME_ALIASES


def fix_name_mishearings(text: str, aliases: tuple[str, ...] | None = None) -> str:
    """Map common robot-name mishearings to ``Reachy`` (word-boundary only)."""
    if not text:
        return ""
    words = aliases if aliases is not None else name_aliases()
    if not words:
        return text
    pat = re.compile(
        r"\b(" + "|".join(re.escape(w) for w in words) + r")\b",
        re.IGNORECASE,
    )
    return pat.sub("Reachy", text)


def polish_transcript(text: str) -> str:
    return fix_name_mishearings(strip_moss_tags(text))


def _label_from_model(model: str) -> str:
    m = (model or "").lower()
    if "moss" in m:
        return "MOSS diarize"
    if "whisper" in m:
        return "Whisper"
    return (model or "STT").strip() or "STT"


def primary_label() -> str:
    override = (os.environ.get(PRIMARY_LABEL_ENV) or "").strip()
    if override:
        return override
    return _label_from_model(remote_model())


def fallback_label() -> str:
    override = (os.environ.get(FALLBACK_LABEL_ENV) or "").strip()
    if override:
        return override
    return DEFAULT_FALLBACK_LABEL


def onboard_label() -> str:
    override = (os.environ.get(ONBOARD_LABEL_ENV) or "").strip()
    if override:
        return override
    return DEFAULT_ONBOARD_LABEL


def backend_label(which: str) -> str:
    key = (which or "").strip().lower()
    if key in ("primary", "remote"):
        return primary_label()
    if key in ("fallback", "remote-fallback"):
        return fallback_label()
    if key == "onboard":
        return onboard_label()
    return which or "stt"


def stack_notes() -> str:
    """Operator-facing local-stack blurb. No hosts or LAN addresses."""
    return (
        f"100% local LAN stack: {primary_label()} STT "
        f"(fallback {fallback_label()}), LiteLLM, and Breeze TTS. "
        "Zero Hugging Face cloud dependency."
    )
