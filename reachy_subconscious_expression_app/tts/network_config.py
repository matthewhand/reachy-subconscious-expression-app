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

DEFAULT_TTS_MODEL = "breeze"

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
