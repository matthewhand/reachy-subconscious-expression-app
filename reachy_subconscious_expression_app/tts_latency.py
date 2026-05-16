"""Per-voice TTS latency tracker — rolling EMA, persisted to disk.

The motion executor reads `estimate(voice_key)` before starting a desire so it
can decide whether to delay wake-up (to let synth get a headstart) when the
expected synth time exceeds the motion duration.

Each synth records its actual elapsed time via `record(voice_key, latency_s)`.
The EMA gives more weight to recent samples (α = 0.3) so changes in cache
state or network conditions converge within a few synths.

Cache hits will pull the EMA down naturally; that's the desired behavior
because subsequent same-text synths really are near-instant.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from pathlib import Path

log = logging.getLogger("tts_latency")

LATENCY_FILE = Path(os.environ.get(
    "REACHY_TTS_LATENCY_FILE", "/tmp/reachy-tts-latency.json"
))
ALPHA = 0.3        # EMA smoothing — higher = more reactive
DEFAULT_S = 1.5    # initial guess for an unknown voice
MIN_SAMPLES_FOR_EMA = 2  # use default until we've seen at least this many


class TTSLatencyTracker:
    """Thread-safe EMA tracker. One process owns the file; multi-writer fine for our case."""

    def __init__(self, path: Path = LATENCY_FILE) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._data: dict[str, dict] = self._load()

    def _load(self) -> dict:
        if not self.path.exists():
            return {}
        try:
            return json.loads(self.path.read_text())
        except Exception:
            log.warning("latency file unreadable; starting fresh")
            return {}

    def _save_locked(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._data, indent=2))
            tmp.replace(self.path)
        except Exception:
            log.warning("latency file save failed", exc_info=True)

    # ---- public API -----------------------------------------------------

    def record(self, voice_key: str, latency_s: float) -> None:
        # Lower-clamp: cache-hit synths return in milliseconds and would
        # collapse the EMA toward zero, causing future head-start logic to
        # underestimate cold-synth duration. Treat anything sub-100ms as if
        # it took 100ms — still preserves the "cache is fast" signal without
        # degenerate behavior.
        latency_s = max(float(latency_s), 0.1)
        with self._lock:
            ent = self._data.get(voice_key) or {
                "ema": latency_s, "samples": 0, "max": 0.0, "last": 0.0,
            }
            ent["ema"] = ALPHA * latency_s + (1 - ALPHA) * ent["ema"]
            ent["samples"] += 1
            ent["max"] = max(float(ent["max"]), latency_s)
            ent["last"] = latency_s
            self._data[voice_key] = ent
            self._save_locked()

    def estimate(self, voice_key: str, default: float = DEFAULT_S) -> float:
        with self._lock:
            ent = self._data.get(voice_key)
            if ent is None or ent.get("samples", 0) < MIN_SAMPLES_FOR_EMA:
                return default
            return float(ent["ema"])

    def snapshot(self) -> dict:
        with self._lock:
            return {k: dict(v) for k, v in self._data.items()}


_default: TTSLatencyTracker | None = None


def tracker() -> TTSLatencyTracker:
    global _default
    if _default is None:
        _default = TTSLatencyTracker()
    return _default
