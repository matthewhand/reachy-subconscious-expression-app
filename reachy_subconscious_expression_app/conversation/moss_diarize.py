"""MOSS moss-diarize batch client and inline-label parser.

OpenAI-style ``POST …/v1/audio/transcriptions`` (multipart file + model).
LAN scope uses the LiteLLM proxy. Speaker labels live only in ``text``:

    [0.06][S01] Hello ...[4.02][4.91][S02] And I am ...[8.88]

``segments`` / ``words`` are null — parse the string. This is not a
substitute for ordinary Whisper / tiny.en STT.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MODEL_ENV = "REACHY_DIARIZE_MOSS_MODEL"
DEFAULT_MODEL = "moss-diarize"
SAMPLE_RATE = 16000

_SEG_START = re.compile(r"\[(\d+(?:\.\d+)?)\]\[S(\d+)\]")
_TS = re.compile(r"\[(\d+(?:\.\d+)?)\]")
_SPEAKER = re.compile(r"\[S(\d+)\]")


@dataclass(frozen=True)
class MossSegment:
    speaker_id: int | None
    text: str
    start_s: float | None
    end_s: float | None


def moss_model() -> str:
    raw = (os.environ.get(MODEL_ENV) or "").strip()
    return raw or DEFAULT_MODEL


def has_speaker_labels(text: str | None) -> bool:
    return bool(_SPEAKER.search(text or ""))


def parse_moss_diarize_text(text: str | None) -> list[MossSegment]:
    """Split ``[start][Sxx] text[end]`` runs into segments."""
    raw = text if isinstance(text, str) else ""
    if not raw.strip():
        return []
    starts = list(_SEG_START.finditer(raw))
    if not starts:
        return [MossSegment(None, raw.strip(), None, None)]

    out: list[MossSegment] = []
    for i, match in enumerate(starts):
        start_s = float(match.group(1))
        speaker_id = int(match.group(2))
        body_from = match.end()
        body_to = starts[i + 1].start() if i + 1 < len(starts) else len(raw)
        body = raw[body_from:body_to]
        end_s: float | None = None
        ts_hits = list(_TS.finditer(body))
        if ts_hits:
            last = ts_hits[-1]
            # The end timestamp is a trailing ``[N]`` with only space after it.
            trailing = body[last.end():]
            if trailing.strip() == "":
                end_s = float(last.group(1))
                body = body[: last.start()]
        out.append(MossSegment(
            speaker_id=speaker_id,
            text=body.strip(),
            start_s=start_s,
            end_s=end_s,
        ))
    return out


def labeled_for_llm(segments: list[MossSegment]) -> str:
    """``Speaker N: …`` lines. Timestamps and ``[Sxx]`` are not spoken later."""
    parts: list[str] = []
    for seg in segments:
        text = (seg.text or "").strip()
        if not text:
            continue
        if seg.speaker_id is None:
            parts.append(text)
        else:
            parts.append(f"Speaker {seg.speaker_id}: {text}")
    return " ".join(parts)


def moss_target() -> tuple[str, str, dict[str, str]] | None:
    """``(url, model, headers)`` for a moss-diarize POST, or None."""
    try:
        from ..core.processing_scope import (
            allows_url,
            current,
            lan_base_url,
            proxy_key,
            stt_targets,
            transcriptions_url,
        )
    except Exception:
        return None
    if current() == "device":
        return None
    model = moss_model()
    # REACHY_LAN_LLM_MODELS is a chat-model allow-list. Do not use it to
    # gate moss-diarize — that would block speaker mode on any robot that
    # already lists its LAN chat aliases. URL + processing_scope decide.

    headers: dict[str, str] = {}
    base = lan_base_url()
    if base and allows_url("diarize", base):
        key = proxy_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return transcriptions_url(base), model, headers

    for t in stt_targets():
        if not allows_url("diarize", t.url):
            continue
        url = t.url
        if key := proxy_key():
            try:
                from ..core.processing_scope import is_proxy_url
                if is_proxy_url(url):
                    headers = {"Authorization": f"Bearer {key}"}
            except Exception:
                pass
        return url, model, headers
    return None


def moss_available() -> bool:
    return moss_target() is not None


async def transcribe_wav(wav_bytes: bytes) -> dict[str, Any]:
    """POST one utterance. Raises on transport / HTTP failure."""
    target = moss_target()
    if target is None:
        raise RuntimeError("moss-diarize endpoint is not configured")
    url, model, headers = target
    timeout = httpx.Timeout(connect=1.0, read=15.0, write=5.0, pool=2.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            url,
            headers=headers,
            files={"file": ("audio.wav", wav_bytes, "audio/wav")},
            data={"model": model},
        )
        if resp.status_code != 200:
            raise RuntimeError(f"moss-diarize HTTP {resp.status_code}")
        try:
            body = resp.json()
        except Exception as exc:
            raise RuntimeError(f"moss-diarize returned non-JSON body: {exc}") from exc
    if not isinstance(body, dict):
        raise RuntimeError("moss-diarize returned a non-object")
    text = body.get("text")
    if text is None:
        raise RuntimeError("moss-diarize returned no text")
    raw_text = str(text)
    if not has_speaker_labels(raw_text):
        raise RuntimeError("moss-diarize returned no speaker labels")
    segs = parse_moss_diarize_text(raw_text)
    labeled = labeled_for_llm(segs)
    if not labeled:
        raise RuntimeError("moss-diarize returned no speaker labels")
    return {
        "raw": raw_text,
        "segments": segs,
        "text_for_llm": labeled,
        "backend": "moss",
        "model": model,
    }
