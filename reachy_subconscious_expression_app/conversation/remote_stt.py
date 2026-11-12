"""Remote STT knobs for the local conversation pipeline (issues #119 / #156).

Primary HTTP model is selectable via ``LOCAL_STT_MODEL`` and sent as
written (``moss-diarize`` stays ``moss-diarize``). Default stays
``whisper-1`` until the robot's env is switched. Fallback keeps the
``whisper`` / ``whisper-1`` loop. LAN auth is ``LOCAL_STT_KEY`` only —
never ``OPENAI_API_KEY``.

Polish keeps ``[Sxx]`` speaker tags for the LLM and drops timestamps.
Filter, barge-in, TTS, and log previews strip tags separately.

No hosts or secrets live here; the robot sets URLs and keys in env.
"""

from __future__ import annotations

import io
import os
import re
import wave
from functools import lru_cache

import httpx
import numpy as np

MODEL_ENV = "LOCAL_STT_MODEL"
FALLBACK_MODEL_ENV = "LOCAL_STT_FALLBACK_MODEL"
PRIMARY_TIMEOUT_ENV = "LOCAL_STT_PRIMARY_TIMEOUT_S"
CONNECT_TIMEOUT_ENV = "LOCAL_STT_PRIMARY_CONNECT_S"
FALLBACK_TIMEOUT_ENV = "LOCAL_STT_FALLBACK_TIMEOUT_S"
LEGACY_TIMEOUT_ENV = "LOCAL_STT_REMOTE_TIMEOUT_S"
KEY_ENV = "LOCAL_STT_KEY"
NAME_ALIASES_ENV = "LOCAL_STT_NAME_ALIASES"
PRIMARY_LABEL_ENV = "LOCAL_STT_LABEL"
FALLBACK_LABEL_ENV = "LOCAL_STT_FALLBACK_LABEL"
ONBOARD_LABEL_ENV = "LOCAL_STT_ONBOARD_LABEL"
TRIM_ENV = "LOCAL_STT_TRIM_SILENCE"
TRIM_PAD_ENV = "LOCAL_STT_TRIM_PAD_S"

DEFAULT_MODEL = "whisper-1"
DEFAULT_FALLBACK_MODELS = ("whisper", "whisper-1")
DEFAULT_PRIMARY_TIMEOUT_S = 9.0
DEFAULT_CONNECT_TIMEOUT_S = 0.75
DEFAULT_WRITE_TIMEOUT_S = 5.0
DEFAULT_POOL_TIMEOUT_S = 1.0
DEFAULT_FALLBACK_TIMEOUT_S = 5.0
DEFAULT_NAME_ALIASES = ("riki", "ricky", "reiki", "rikki")
DEFAULT_FALLBACK_LABEL = "Whisper"
DEFAULT_ONBOARD_LABEL = "onboard tiny.en"
DEFAULT_TRIM_PAD_S = 0.2
_TRIM_FRAME_S = 0.02
_TRIM_ABS_FLOOR = 400.0
_TRIM_REL = 0.12

_TS_TAG = re.compile(r"\[\d+(?:\.\d+)?\]")
_SPEAKER_TAG = re.compile(r"\[S\d+\]")
_BARE_SPEAKER = re.compile(r"\bS\d+\b")
_NEMO_TAG = re.compile(r"<speaker_\d+>", re.IGNORECASE)
_SPEAKER_COLON = re.compile(r"\bSpeaker\s+\d+\s*:\s*", re.IGNORECASE)
_TAG_NEEDS_TRAIL_SPACE = re.compile(r"(\[S\d+\])(?=\S)")
_TAG_NEEDS_LEAD_SPACE = re.compile(r"(?<=\S)(\[S\d+\])")
_WS = re.compile(r"\s+")

# Roadmap only: stable cross-clip identity would need ECAPA or WeSpeaker
# embeddings. Those are not on the hub today; [Sxx] labels reset each clip.
# The configured LOCAL_STT_MODEL is sent unchanged — the hub lists
# moss-diarize, not moss_transcribe_diarize (issue #161).

SPEAKER_TAG_GUIDANCE = (
    "## SPEAKER TAGS\n"
    "Transcripts may include anonymous per-clip labels like [S01] and [S02], "
    "or temporary session labels like Speaker 1: / <speaker_1>. "
    "These numbers are session labels, not identities — they may reset or "
    "renumber after a clip or a diarize reset. "
    "Use conversational context (names said, who replied to whom) to learn "
    "who is who. Notice when more than one person is talking and address "
    "the right one. Keep the persona. Never speak the labels aloud."
)

TOOL_SPEAKER_NOTE = (
    " Transcripts may include anonymous [S01]/[S02] or Speaker N: labels "
    "that reset or renumber; they are not people IDs. Use conversational "
    "context to track speakers and address the right person. Never speak "
    "the labels."
)


def remote_model() -> str:
    v = (os.environ.get(MODEL_ENV) or DEFAULT_MODEL).strip() or DEFAULT_MODEL
    return v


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
    """Read budget (seconds) for the primary LAN STT POST.

    ``LOCAL_STT_PRIMARY_TIMEOUT_S`` wins; otherwise the legacy shared
    ``LOCAL_STT_REMOTE_TIMEOUT_S`` (default 9.0). This is the *read*
    window, not a total cut — see :func:`primary_httpx_timeout`.
    """
    primary = os.environ.get(PRIMARY_TIMEOUT_ENV)
    if (primary or "").strip():
        return _clamp_timeout(primary, DEFAULT_PRIMARY_TIMEOUT_S)
    return _clamp_timeout(os.environ.get(LEGACY_TIMEOUT_ENV), DEFAULT_PRIMARY_TIMEOUT_S)


def connect_timeout_s() -> float:
    """Connect budget for primary/fallback STT (default 0.75 s)."""
    return _clamp_timeout(
        os.environ.get(CONNECT_TIMEOUT_ENV), DEFAULT_CONNECT_TIMEOUT_S)


def primary_httpx_timeout() -> httpx.Timeout:
    """Short connect, long read — do not cut a connected MOSS request at 2 s."""
    return httpx.Timeout(
        connect=connect_timeout_s(),
        read=primary_timeout_s(),
        write=DEFAULT_WRITE_TIMEOUT_S,
        pool=DEFAULT_POOL_TIMEOUT_S,
    )


def fallback_httpx_timeout(read_s: float | None = None) -> httpx.Timeout:
    """Same split timeout for fallback Whisper; ``read_s`` caps a shared deadline."""
    read = fallback_timeout_s() if read_s is None else max(0.05, float(read_s))
    return httpx.Timeout(
        connect=connect_timeout_s(),
        read=read,
        write=DEFAULT_WRITE_TIMEOUT_S,
        pool=DEFAULT_POOL_TIMEOUT_S,
    )


def fallback_timeout_s() -> float:
    """Shared deadline (seconds) across fallback LAN STT models (default 5.0)."""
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


def strip_speaker_tags(text: str) -> str:
    """Drop ``[Sxx]`` only; keep timestamps and words."""
    if not text:
        return ""
    return _WS.sub(" ", _SPEAKER_TAG.sub(" ", text)).strip()


def speaker_count(text: str) -> int:
    """Distinct ``[Sxx]`` labels in this clip (0 when untagged)."""
    return len(set(_SPEAKER_TAG.findall(text or "")))


def normalize_diarized_transcript(text: str) -> str:
    """Keep ``[Sxx]``; drop timestamps; put a space around jammed tags."""
    if not text:
        return ""
    out = _TS_TAG.sub(" ", text)
    out = _TAG_NEEDS_TRAIL_SPACE.sub(r"\1 ", out)
    out = _TAG_NEEDS_LEAD_SPACE.sub(r" \1", out)
    return _WS.sub(" ", out).strip()


def sanitize_tts_speaker_labels(text: str) -> str:
    """Drop moss / NeMo speaker labels so TTS never speaks them."""
    if not text:
        return ""
    out = _SPEAKER_TAG.sub(" ", text)
    out = _NEMO_TAG.sub(" ", out)
    out = _SPEAKER_COLON.sub(" ", out)
    out = _BARE_SPEAKER.sub(" ", out)
    return _WS.sub(" ", out).strip()


def name_aliases() -> tuple[str, ...]:
    raw = (os.environ.get(NAME_ALIASES_ENV) or "").strip()
    if not raw:
        return DEFAULT_NAME_ALIASES
    aliases = tuple(p.strip() for p in raw.split(",") if p.strip())
    return aliases or DEFAULT_NAME_ALIASES


@lru_cache(maxsize=16)
def _mishearing_pattern(words: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(
        r"\b(" + "|".join(re.escape(w) for w in words) + r")\b",
        re.IGNORECASE,
    )


def fix_name_mishearings(text: str, aliases: tuple[str, ...] | None = None) -> str:
    """Map common robot-name mishearings to ``Reachy`` (word-boundary only)."""
    if not text:
        return ""
    words = aliases if aliases is not None else name_aliases()
    if not words:
        return text
    return _mishearing_pattern(words).sub("Reachy", text)


def polish_transcript(text: str) -> str:
    """Fix name mishearings; keep speaker tags, drop timestamps."""
    return fix_name_mishearings(normalize_diarized_transcript(text))


def display_stt_label(label: str) -> str:
    """Show a configured label as-is when it already says STT; else append it."""
    text = (label or "").strip()
    if not text:
        return "STT"
    if re.search(r"\bstt\b", text, re.IGNORECASE):
        return text
    return f"{text} STT"


def trim_silence_enabled() -> bool:
    raw = (os.environ.get(TRIM_ENV) or "1").strip().lower()
    return raw not in ("0", "off", "false", "no")


def trim_pad_s() -> float:
    try:
        n = float(os.environ.get(TRIM_PAD_ENV) or DEFAULT_TRIM_PAD_S)
    except (TypeError, ValueError):
        n = DEFAULT_TRIM_PAD_S
    return max(0.05, min(n, 0.6))


def trim_silence_pcm16(pcm: bytes, sample_rate: int = 16000) -> bytes:
    """Drop leading/trailing near-silent frames; keep ``trim_pad_s`` of pad.

    Cheap RMS on ~20 ms frames (numpy only). All-silent clips return ``b""``.
    Disabled via ``LOCAL_STT_TRIM_SILENCE=0``.
    """
    if not pcm:
        return b""
    if not trim_silence_enabled():
        return pcm
    try:
        rate = int(sample_rate) or 16000
    except (TypeError, ValueError):
        rate = 16000
    samples = np.frombuffer(pcm, dtype=np.int16)
    if samples.size == 0:
        return b""
    frame = max(1, int(rate * _TRIM_FRAME_S))
    n = (samples.size // frame) * frame
    if n == 0:
        return b""
    framed = samples[:n].astype(np.float32).reshape(-1, frame)
    rms = np.sqrt(np.mean(framed * framed, axis=1))
    peak = float(rms.max()) if rms.size else 0.0
    if peak < _TRIM_ABS_FLOOR:
        return b""
    thresh = max(_TRIM_ABS_FLOOR, peak * _TRIM_REL)
    voiced = np.nonzero(rms >= thresh)[0]
    if voiced.size == 0:
        return b""
    pad = int(round(trim_pad_s() / _TRIM_FRAME_S))
    start = max(0, int(voiced[0]) - pad) * frame
    end = min(samples.size, (int(voiced[-1]) + 1 + pad) * frame)
    return samples[start:end].tobytes()


def trim_silence_wav(wav_bytes: bytes) -> bytes:
    """Trim a mono WAV; all-silent → ``b""``. Pass-through when trim is off."""
    if not wav_bytes:
        return b""
    if not trim_silence_enabled():
        return wav_bytes
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            rate = wf.getframerate()
            sw = wf.getsampwidth()
            ch = wf.getnchannels()
            pcm = wf.readframes(wf.getnframes())
    except Exception:
        return wav_bytes
    if sw != 2 or ch != 1:
        return wav_bytes
    trimmed = trim_silence_pcm16(pcm, rate)
    if not trimmed:
        return b""
    if trimmed == pcm:
        return wav_bytes
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(rate)
        wf.writeframes(trimmed)
    return buf.getvalue()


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
        f"100% local LAN stack: {display_stt_label(primary_label())} "
        f"(fallback {display_stt_label(fallback_label())}), LiteLLM, "
        "and Breeze TTS. Zero Hugging Face cloud dependency."
    )
