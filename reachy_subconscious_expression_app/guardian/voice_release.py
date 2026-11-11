"""Release a sleep-locked Reachy by voice (issue #62).

A locked Reachy ignores wake words, so with the web UI optional there has to be
a way out from its own mic. Design:

* While SLEEPING + locked, a wake-word detection (the detectors keep running;
  that is the existing "logged and ignored" path) opens one short **release
  window**: the next few seconds of mic audio are held **in memory only**, cut
  off by a pause after speech or a hard cap, transcribed on-board (no network),
  and then dropped. Nothing is ever written to disk or logged — only the
  decision ("unlock" / "wake" / no match) is logged.
* "unlock sleep" / "release the lock" -> clear the lock, stay asleep (the wake
  word works normally again).
* "wake up for real" / "wake up properly" -> deliberate wake into chat (clears
  the lock).
* Anything else: ignored, still locked.

Env knobs: ``REACHY_VOICE_RELEASE`` (``on`` default | ``off``),
``REACHY_VOICE_RELEASE_MAX_S`` (window cap, default 7), ``..._SILENCE_S`` (pause
that ends the window after speech, default 1.0), ``..._MIN_RMS`` (speech level,
default 0.012).
"""
from __future__ import annotations

import logging
import os
import re
import threading
import time
from typing import Optional

log = logging.getLogger("voice-release")

ACTION_UNLOCK = "unlock"
ACTION_WAKE = "wake"

_UNLOCK_RE = re.compile(
    r"\b(un\s*-?\s*lock\s+(the\s+)?(sleep|sleeping|lock|me|yourself|reachy)?"
    r"|release\s+(the\s+)?(sleep\s+)?lock"
    r"|clear\s+(the\s+)?sleep\s+lock"
    r"|sleep\s+un\s*-?\s*lock)\b", re.I)
_WAKE_RE = re.compile(
    r"\bwake\s+up\s+(for\s+real|properly|for\s+good|now)\b"
    r"|\bwake\s+(yourself\s+)?up\s+for\s+real\b", re.I)


def enabled() -> bool:
    raw = (os.environ.get("REACHY_VOICE_RELEASE") or "").strip().lower()
    return raw not in ("0", "off", "false", "no", "disabled")


def _envf(name: str, default: float, lo: float, hi: float) -> float:
    try:
        v = float(os.environ.get(name) or default)
    except ValueError:
        return default
    return max(lo, min(hi, v))


def classify(text: Optional[str]) -> Optional[str]:
    """Map a transcript to ``unlock`` / ``wake`` / None. "wake up for real"
    wins over a stray "unlock"."""
    if not text:
        return None
    t = " ".join(str(text).replace(",", " ").replace(".", " ").split())
    if _WAKE_RE.search(t):
        return ACTION_WAKE
    if _UNLOCK_RE.search(t):
        return ACTION_UNLOCK
    return None


class ReleaseWindow:
    """Collect mic blocks (int16 mono PCM bytes) until a pause after speech or
    the cap. ``push`` is called from the listener's audio thread."""

    SAMPLE_RATE = 16000

    def __init__(self, *, max_s: Optional[float] = None,
                 silence_s: Optional[float] = None,
                 min_rms: Optional[float] = None,
                 clock=time.monotonic) -> None:
        self.max_s = max_s if max_s is not None else _envf(
            "REACHY_VOICE_RELEASE_MAX_S", 7.0, 2.0, 15.0)
        self.silence_s = silence_s if silence_s is not None else _envf(
            "REACHY_VOICE_RELEASE_SILENCE_S", 1.0, 0.3, 5.0)
        self.min_rms = min_rms if min_rms is not None else _envf(
            "REACHY_VOICE_RELEASE_MIN_RMS", 0.012, 0.001, 0.5)
        self._clock = clock
        self._t0 = clock()
        self._buf: list[bytes] = []
        self._speech_seen = False
        self._last_speech = self._t0
        self._done = threading.Event()

    @staticmethod
    def _rms(pcm: bytes) -> float:
        import numpy as np
        a = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        return float(np.sqrt(np.mean(a * a))) if a.size else 0.0

    def push(self, pcm: bytes) -> None:
        if self._done.is_set():
            return
        now = self._clock()
        self._buf.append(pcm)
        if self._rms(pcm) >= self.min_rms:
            self._speech_seen = True
            self._last_speech = now
        if now - self._t0 >= self.max_s:
            self._done.set()
        elif self._speech_seen and now - self._last_speech >= self.silence_s:
            self._done.set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._done.wait(self.max_s + 2.0 if timeout is None else timeout)

    def close(self) -> None:
        self._done.set()

    @property
    def speech_seen(self) -> bool:
        return self._speech_seen

    def take_audio(self) -> bytes:
        """The held audio, handing over ownership (the window forgets it)."""
        data, self._buf = b"".join(self._buf), []
        return data
