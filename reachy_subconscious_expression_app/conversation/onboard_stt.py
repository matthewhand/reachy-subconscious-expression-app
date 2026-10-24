"""On-board speech-to-text for the local conversation pipeline.

``faster-whisper`` (CTranslate2) running on the robot's own CPU: no network
hop, so a turn's STT latency is bounded and predictable even when the remote
Whisper services are down. The model is loaded lazily, once per process, and
kept warm across chat sessions (the folded conv loop restarts per chat, the
guardian process does not).

Config (env, read at use time):

* ``LOCAL_STT_MODE``            ``auto`` (default) | ``onboard`` | ``remote``.
  ``auto`` = remote first (split connect/read timeout, then the fallback
  URL). Live chat does not call on-board tiny.en (issue #147).
  ``onboard`` = never call the network. ``remote`` = HTTP only.
* ``LOCAL_STT_REMOTE_TIMEOUT_S``  Legacy primary *read* budget in seconds
  (default ``9.0`` via ``remote_stt``). Prefer ``LOCAL_STT_PRIMARY_TIMEOUT_S`` /
  ``LOCAL_STT_FALLBACK_TIMEOUT_S`` (issue #119).
* ``LOCAL_STT_ONBOARD_MODEL``   faster-whisper model name (default ``tiny.en``: measured ~2x
  faster than base.en on the Pi under live load, accuracy fine for chat).
* ``LOCAL_STT_ONBOARD_THREADS`` CPU threads for CTranslate2 (default 2, capped
  at the core count). Issue #56 (C8): 4 threads on the 4-core CM4 fought the
  pose tracker for every core (~6 s per turn under load).
* ``LOCAL_STT_ONBOARD_ALLOW_DOWNLOAD`` ``1`` lets faster-whisper fetch a model
  that is not in the local HF cache. Default off: no runtime downloads — a
  missing model makes on-board unavailable (``auto`` then uses remote).

The model loader is injectable so tests never import ctranslate2.
"""

from __future__ import annotations

import logging
import os
import threading
import time
from typing import Any, Callable, Optional

import numpy as np

log = logging.getLogger("conversation.onboard_stt")

MODE_ENV = "LOCAL_STT_MODE"
MODEL_ENV = "LOCAL_STT_ONBOARD_MODEL"
THREADS_ENV = "LOCAL_STT_ONBOARD_THREADS"
DOWNLOAD_ENV = "LOCAL_STT_ONBOARD_ALLOW_DOWNLOAD"
TIMEOUT_ENV = "LOCAL_STT_REMOTE_TIMEOUT_S"

MODES = ("auto", "onboard", "remote")
DEFAULT_MODE = "auto"
DEFAULT_MODEL = "tiny.en"
DEFAULT_THREADS = 2
DEFAULT_REMOTE_TIMEOUT_S = 2.0
# Issue #56 (C8): a failed model load is retried with backoff instead of
# disabling on-board STT for the life of the process.
RETRY_BASE_S = 30.0
RETRY_MAX_S = 600.0


def stt_mode() -> str:
    """``auto`` | ``onboard`` | ``remote`` (unknown values -> ``auto``).

    ``processing_scope=device`` forces ``onboard`` so chat never POSTs STT.
    """
    try:
        from ..core.processing_scope import stt_mode_override
        ovr = stt_mode_override()
        if ovr in MODES:
            return ovr
    except Exception:
        pass
    v = (os.environ.get(MODE_ENV) or DEFAULT_MODE).strip().lower()
    return v if v in MODES else DEFAULT_MODE


def prefers_remote(mode: Optional[str] = None) -> bool:
    """True when this mode should try the remote Whisper path first."""
    return (mode or stt_mode()) != "onboard"


def remote_timeout_s() -> float:
    """Seconds allowed for remote STT (primary + fallback share this budget)."""
    try:
        n = float(os.environ.get(TIMEOUT_ENV) or DEFAULT_REMOTE_TIMEOUT_S)
    except ValueError:
        n = DEFAULT_REMOTE_TIMEOUT_S
    return max(0.3, min(n, 15.0))


def _env_threads() -> int:
    cores = os.cpu_count() or DEFAULT_THREADS
    try:
        n = int(os.environ.get(THREADS_ENV, DEFAULT_THREADS))
    except ValueError:
        n = DEFAULT_THREADS
    return max(1, min(n, cores))


def _default_loader(model_name: str, threads: int, local_only: bool) -> Any:
    from faster_whisper import WhisperModel  # heavy, deferred

    log.info("on-board STT: loading faster-whisper %s (int8, cpu, threads=%d, "
             "local_only=%s)", model_name, threads, local_only)
    return WhisperModel(model_name, device="cpu", compute_type="int8",
                        cpu_threads=threads, local_files_only=local_only)


class OnboardWhisper:
    """Lazy, thread-safe faster-whisper wrapper. ``transcribe_pcm16`` returns
    the text, or None when on-board STT is unavailable (missing package or
    model, load failure) so callers can fall back."""

    def __init__(self, model_name: Optional[str] = None, *,
                 loader: Optional[Callable[[str, int, bool], Any]] = None) -> None:
        self.model_name = model_name or os.environ.get(MODEL_ENV) or DEFAULT_MODEL
        self._loader = loader or _default_loader
        self._model: Any = None
        self._failed = False
        self._failures = 0
        self._retry_at = 0.0
        self._lock = threading.Lock()
        # Issue #56 (C7): one inference at a time. ``asyncio.to_thread`` work
        # cannot be cancelled, so overlapping barge-in turns used to run
        # several transcriptions at once and oversubscribe the CPU.
        self._infer_lock = threading.Lock()

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def available(self) -> bool:
        """False only while a failed load is in its retry backoff window."""
        return not (self._failed and time.monotonic() < self._retry_at)

    def _ensure(self) -> bool:
        if self._model is not None:
            return True
        if self._failed and time.monotonic() < self._retry_at:
            return False
        with self._lock:
            if self._model is not None:
                return True
            if self._failed and time.monotonic() < self._retry_at:
                return False
            local_only = os.environ.get(DOWNLOAD_ENV, "0").strip() not in ("1", "true", "yes")
            t0 = time.monotonic()
            try:
                self._model = self._loader(self.model_name, _env_threads(), local_only)
            except Exception:
                self._failures += 1
                delay = min(RETRY_MAX_S, RETRY_BASE_S * (2 ** (self._failures - 1)))
                self._failed = True
                self._retry_at = time.monotonic() + delay
                log.warning("on-board STT unavailable (model %s) — remote STT; "
                            "retrying the load in %.0fs (failure #%d)",
                            self.model_name, delay, self._failures, exc_info=True)
                return False
            self._failed = False
            self._failures = 0
            log.info("on-board STT: %s ready in %.1fs", self.model_name,
                     time.monotonic() - t0)
        return True

    def warm(self) -> bool:
        """Load the model now (call off the audio path, e.g. a thread)."""
        return self._ensure()

    def transcribe_pcm16(self, pcm: bytes, sample_rate: int = 16000, *,
                         is_current: Optional[Callable[[], bool]] = None,
                         ) -> Optional[str]:
        """16-bit mono PCM -> text ('' for silence), or None if unavailable.

        ``is_current`` (optional): checked once this call holds the inference
        lock; when it returns False the utterance was superseded (barge-in)
        and '' is returned without running the model."""
        if not self._ensure():
            return None
        if sample_rate != 16000:
            log.warning("on-board STT expects 16 kHz audio, got %d", sample_rate)
        audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768.0
        with self._infer_lock:
            if is_current is not None:
                try:
                    if not is_current():
                        log.info("on-board STT: skipping superseded utterance")
                        return ""
                except Exception:
                    pass
            t0 = time.monotonic()
            from ..core.cpu_budget import heavy_inference
            with heavy_inference("stt"):
                segments, _info = self._model.transcribe(
                    audio, language="en", beam_size=1, best_of=1,
                    temperature=0.0, condition_on_previous_text=False,
                    vad_filter=False, without_timestamps=True)
                # faster-whisper decodes lazily: consume inside the lock.
                text = " ".join(s.text.strip() for s in segments).strip()
        log.info("on-board STT: %.1fs audio -> %d chars in %.2fs",
                 len(audio) / 16000.0, len(text), time.monotonic() - t0)
        return text


_shared: Optional[OnboardWhisper] = None
_shared_lock = threading.Lock()


def shared() -> OnboardWhisper:
    """Process-wide instance (kept warm across chat sessions)."""
    global _shared
    with _shared_lock:
        if _shared is None:
            _shared = OnboardWhisper()
        return _shared


def warm_in_background() -> None:
    """Start loading the shared model in a daemon thread (no-op once loaded)."""
    inst = shared()
    if inst.loaded or not inst.available:
        return
    threading.Thread(target=inst.warm, name="onboard-stt-warm", daemon=True).start()
