"""Haru-4B character card + steering options for Reachy (issue #273).

Haru has no system prompt and no tools. What it takes is speech.cpp's
``/v1/dialogue`` start message: ``sample_rate`` plus the model's request
options by name (speech.cpp docs/server.md, "Conversations"):

* the character card - ``name``, ``persona``, ``gender``, ``backchannel``,
  ``other_name``, ``relationship``, ``situation`` - written in the
  conversation's ``language``, which must not be ``auto`` once any card field
  is set (docs/models/haru.md, "The character card");
* sampling / turn-taking - ``temperature``, ``top_k``, ``top_p``,
  ``guidance_scale`` (1..2), ``eop_bias`` (logit added to "start speaking"),
  ``speak_first`` (docs/models/haru.md, "Options").

Every one of those options is flagged ``"steers": true`` in the server's
``GET /v1/models`` (docs/c-api.md: an option "steers" when it changes what the
model does). There is no single option literally called "steering".

Persisted to a small JSON file in the state dir (``REACHY_HARU_SETTINGS_FILE``
overrides); validated and clamped on write and read like user_settings.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from pathlib import Path
from typing import Any

from ..core.state_paths import persistent_path

log = logging.getLogger("haru_config")

FILE_ENV = "REACHY_HARU_SETTINGS_FILE"
SAMPLE_RATE = 24000
MAX_TEXT = 400

LANGUAGES = ("de", "en", "es", "fr", "ja", "ko", "pt", "ru", "zh")
BACKCHANNELS = ("low", "mid", "high")
GENDERS = ("", "female", "male")
TEXT_FIELDS = ("name", "persona", "other_name", "relationship", "situation")

# Reachy's defaults. Sampling numbers are the official session's
# (haru.md "Options": temperature 0.7, top_k 25, top_p 1, guidance 1.5,
# eop_bias 0). backchannel "low": Reachy's speaker sits next to its mic, so
# frequent "mm-hm"s feed back into a full-duplex model.
DEFAULTS: dict[str, Any] = {
    "language": "en",
    "name": "",  # empty -> the active Reachy persona's name (else "Reachy")
    "persona": "",  # empty -> the active Reachy persona's attitude, capped
    "gender": "",
    "backchannel": "low",
    "other_name": "",
    "relationship": "a small desk robot and a person in its household",
    "situation": "chatting at home",
    "temperature": 0.7,
    "top_k": 25,
    "top_p": 1.0,
    "guidance_scale": 1.5,
    "eop_bias": 0.0,
    "speak_first": False,
}

FALLBACK_PERSONA = (
    "A small, friendly, curious robot. Speaks English in short, warm, "
    "playful sentences."
)

# What the Haru path can and cannot do, for the Settings card.
CAPABILITIES: dict[str, dict[str, Any]] = {
    "persona": {"supported": True,
                "reason": "Haru's character card (name, persona, relationship, situation)."},
    "steering": {"supported": True,
                 "reason": "backchannel, eop_bias, guidance_scale, temperature, speak_first."},
    "system_prompt": {"supported": False,
                      "reason": "No system prompt: the character card is the only prompt."},
    "tools": {"supported": False,
              "reason": "Haru-4B is a speech-to-speech base model with no tool calling."},
    "llm_model": {"supported": False,
                  "reason": "Haru speaks directly; no separate STT, LLM or TTS."},
}

_lock = threading.Lock()
_cache: dict[str, Any] = {"key": None, "data": None}
_CTRL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def settings_file() -> Path:
    return persistent_path(FILE_ENV, "haru-settings.json")


def reset_cache_for_tests() -> None:
    _cache["key"] = None
    _cache["data"] = None


def _clean_text(v: Any) -> str:
    s = _CTRL.sub(" ", str(v if v is not None else "")).strip()
    return re.sub(r"\s+", " ", s)[:MAX_TEXT]


def _num(key: str, v: Any, lo: float, hi: float) -> float:
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number") from None
    if f != f or f < lo or f > hi:
        raise ValueError(f"{key} must be between {lo:g} and {hi:g}")
    return f


def coerce(key: str, v: Any) -> Any:
    if key == "language":
        s = str(v or "").strip().lower()
        if s not in LANGUAGES:
            raise ValueError("language must be one of " + ", ".join(LANGUAGES)
                             + " (a character card needs a language, not auto)")
        return s
    if key in TEXT_FIELDS:
        return _clean_text(v)
    if key == "backchannel":
        s = str(v or "").strip().lower()
        if s not in BACKCHANNELS:
            raise ValueError("backchannel must be low, mid or high")
        return s
    if key == "gender":
        s = str(v or "").strip().lower()
        if s not in GENDERS:
            raise ValueError("gender must be female, male or unset")
        return s
    if key == "temperature":
        return _num(key, v, 0.0, 2.0)
    if key == "top_p":
        f = _num(key, v, 0.0, 1.0)
        if f <= 0:
            raise ValueError("top_p must be above 0")
        return f
    if key == "top_k":
        return int(_num(key, v, 0, 1000))
    if key == "guidance_scale":
        return _num(key, v, 1.0, 2.0)
    if key == "eop_bias":
        return _num(key, v, -10.0, 10.0)
    if key == "speak_first":
        if isinstance(v, bool):
            return v
        s = str(v).strip().lower()
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off", ""):
            return False
        raise ValueError("speak_first must be true or false")
    raise ValueError(f"unknown Haru option {key!r}")


def _read_file() -> dict[str, Any]:
    p = settings_file()
    try:
        st = p.stat()
        key = (str(p), st.st_mtime_ns, st.st_size)
    except OSError:
        key = (str(p), None, None)
    if _cache["key"] == key and _cache["data"] is not None:
        return dict(_cache["data"])
    raw: dict[str, Any] = {}
    if key[1] is not None:
        try:
            raw = json.loads(p.read_text(encoding="utf-8")) or {}
        except Exception:
            log.warning("haru settings unreadable; using defaults")
            raw = {}
    data: dict[str, Any] = {}
    for k, v in raw.items() if isinstance(raw, dict) else ():
        if k in DEFAULTS:
            try:
                data[k] = coerce(k, v)
            except ValueError:
                pass
    _cache.update(key=key, data=data)
    return dict(data)


def load() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    cfg.update(_read_file())
    return cfg


def save(changes: dict[str, Any]) -> dict[str, Any]:
    """Validate ``changes`` and persist them. Raises ValueError, writes nothing, on any bad value."""
    if not isinstance(changes, dict):
        raise ValueError("expected an object")
    clean = {k: coerce(k, v) for k, v in changes.items()}
    with _lock:
        stored = _read_file()
        stored.update(clean)
        merged = dict(DEFAULTS)
        merged.update(stored)
        if merged.get("language") not in LANGUAGES:
            raise ValueError("a character card needs a language, not auto")
        p = settings_file()
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + ".tmp")
        tmp.write_text(json.dumps(stored, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, p)
        reset_cache_for_tests()
    return load()


def _reachy_persona_text() -> str:
    try:
        from ..identity.personas import current_persona
        p = current_persona()
        return _clean_text(getattr(p, "attitude", "") or getattr(p, "description", ""))
    except Exception:
        return ""


def _reachy_persona_name() -> str:
    try:
        from ..identity.personas import current_persona
        return _clean_text(getattr(current_persona(), "name", ""))
    except Exception:
        return ""


def start_message(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``{"type":"start", ...}`` message for one Haru conversation."""
    cfg = dict(load() if cfg is None else cfg)
    if not cfg.get("name"):
        cfg["name"] = _reachy_persona_name() or "Reachy"
    if not cfg.get("persona"):
        cfg["persona"] = _reachy_persona_text() or FALLBACK_PERSONA
    msg: dict[str, Any] = {"type": "start", "sample_rate": SAMPLE_RATE}
    for k in DEFAULTS:
        v = cfg.get(k)
        if v in ("", None):
            continue
        if k == "speak_first" and v is False:
            continue
        msg[k] = v
    return msg
