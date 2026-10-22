"""Pluggable TTS audio sink (M62).

Historically the subconscious played every TTS clip with ``aplay -D
plug:reachymini_audio_sink`` — both the simple blocking ``speak()`` path and
the motion-executor's lockstep ``Popen`` path. That is correct for standalone
deployment, but once we fold the conversation loop in-process (M62) the conv
app owns the SDK audio pipeline (``robot.media``) and we want a SINGLE audio
owner rather than two processes contending for the speaker.

This module introduces a small seam:

  * ``AudioSink`` — protocol with ``play_blocking`` and ``play_async``.
  * ``AplayAudioSink`` — the default. ``play_async`` returns a real
    ``subprocess.Popen`` so the motion executor's poll/wait/kill logic is
    byte-for-byte unchanged when no media sink is registered.
  * ``MediaAudioSink`` — reads the WAV and pushes PCM through
    ``reachy.media``, so subconscious speech shares the one audio device with
    the conversation. ``play_async`` returns a ``_MediaPlayback`` handle that
    mimics the subset of ``Popen`` the executor uses (``poll``/``wait``/
    ``kill``), including raising ``subprocess.TimeoutExpired`` from ``wait``.

The active sink is process-global. ``speak()`` and the motion executor call
``get_sink()``; the folded app shell calls ``set_sink(MediaAudioSink(reachy))``
once it owns the connection. Standalone never sets it, so the default aplay
path — and every existing test — is untouched.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from pathlib import Path
from typing import Protocol, runtime_checkable

log = logging.getLogger("tts.sink")


@runtime_checkable
class PlaybackHandle(Protocol):
    """The subset of ``subprocess.Popen`` the motion executor relies on."""

    def poll(self) -> int | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def kill(self) -> None: ...


class AudioSink(Protocol):
    def play_blocking(self, wav_path: str | Path) -> bool: ...

    def play_async(self, wav_path: str | Path) -> PlaybackHandle | None: ...


# --------------------------------------------------------------------------
# Optional peak normalization (operator toggle; DEFAULT OFF)
# --------------------------------------------------------------------------

def _mark_own_speech(wav_path: str | Path, duration_s: float | None = None) -> None:
    """Tell the conversation pipeline this clip is Reachy speaking (issue #151)."""
    try:
        from ..core import barge_signal
        if duration_s is not None and duration_s > 0:
            barge_signal.note_own_speech(duration_s)
        else:
            barge_signal.note_own_speech_wav(wav_path)
    except Exception:
        log.debug("own-speech mark failed (non-fatal)", exc_info=True)


def _clear_own_speech() -> None:
    try:
        from ..core import barge_signal
        barge_signal.clear_own_speech()
    except Exception:
        log.debug("own-speech clear failed (non-fatal)", exc_info=True)


def _maybe_normalized_wav(wav_path: str | Path) -> str | Path:
    """Return a peak-normalized WAV path if the toggle is on, else ``wav_path``.

    Used by the file-based aplay sink. When normalization is off this is a
    single cheap config read and the original path is returned unchanged
    (so the historical aplay behaviour — and its tests — are untouched). A
    normalize failure is non-fatal: we fall back to the original clip.
    """
    from . import normalize as _norm

    if not _norm.enabled():
        return wav_path
    try:
        return _norm.normalized_wav_file(wav_path, _norm.target())
    except Exception:
        log.debug("normalize wav failed (non-fatal); playing original",
                  exc_info=True)
        return wav_path


# --------------------------------------------------------------------------
# Default: aplay (standalone — byte-for-byte historical behaviour)
# --------------------------------------------------------------------------

class AplayAudioSink:
    """Plays via ``aplay -D <device>``. The default sink."""

    def __init__(self, device: str | None = None) -> None:
        # Resolve lazily from the engines module so the env override
        # (REACHY_TTS_AUDIO_SINK) stays the single source of truth.
        self._device = device

    def _dev(self) -> str:
        if self._device is not None:
            return self._device
        from .engines import AUDIO_DEVICE
        return AUDIO_DEVICE

    def play_blocking(self, wav_path: str | Path) -> bool:
        wav_path = _maybe_normalized_wav(wav_path)
        # Mark at start so barge-in is suppressed *during* play. Clear if
        # aplay never actually starts (issue #151).
        _mark_own_speech(wav_path)
        try:
            rc = subprocess.run(
                ["aplay", "-q", "-D", self._dev(), str(wav_path)],
                capture_output=True, text=True, timeout=60,
            )
        except Exception:
            log.exception("aplay (blocking) failed")
            _clear_own_speech()
            return False
        if rc.returncode != 0:
            log.warning("aplay rc=%d stderr=%r", rc.returncode, rc.stderr[:200])
            _clear_own_speech()
            return False
        return True

    def play_async(self, wav_path: str | Path) -> PlaybackHandle | None:
        wav_path = _maybe_normalized_wav(wav_path)
        try:
            proc = subprocess.Popen(
                ["aplay", "-q", "-D", self._dev(), str(wav_path)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            log.exception("aplay (async) Popen failed")
            return None
        _mark_own_speech(wav_path)
        return proc


# --------------------------------------------------------------------------
# Folded: push PCM through robot.media (single audio owner)
# --------------------------------------------------------------------------

def _load_wav_float32(wav_path: str | Path) -> tuple["object", int]:
    """Return (mono float32 samples in [-1, 1], sample_rate). Lazy numpy."""
    import wave

    import numpy as np

    with wave.open(str(wav_path), "rb") as w:
        rate = w.getframerate()
        n_channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        frames = w.readframes(w.getnframes())

    if sampwidth == 2:
        data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    elif sampwidth == 1:
        data = (np.frombuffer(frames, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 4:
        data = np.frombuffer(frames, dtype=np.int32).astype(np.float32) / 2147483648.0
    else:
        raise ValueError(f"unsupported WAV sample width: {sampwidth} bytes")

    if n_channels > 1:
        data = data.reshape(-1, n_channels)[:, 0]
    return data, rate


def _resample_to(samples: "object", src_rate: int, dst_rate: int) -> "object":
    import numpy as np

    if src_rate == dst_rate:
        return samples
    from scipy.signal import resample  # type: ignore

    n = int(len(samples) * dst_rate / src_rate)
    if n <= 0:
        return np.zeros(0, dtype=np.float32)
    return resample(samples, n).astype(np.float32)


class _MediaPlayback:
    """A Popen-shaped handle over a fire-and-forget media push.

    Media playback is buffered: once we've pushed the PCM there is no process
    to wait on, so we model completion as a wall-clock deadline = now +
    clip_duration. ``poll`` is None until the deadline; ``wait`` blocks up to
    ``timeout`` and raises ``subprocess.TimeoutExpired`` (matching the
    executor's existing except clause); ``kill`` flushes the player buffer.
    """

    def __init__(self, reachy: object, duration_s: float) -> None:
        self._reachy = reachy
        self._deadline = time.monotonic() + max(0.0, duration_s)
        self._killed = False

    def poll(self) -> int | None:
        if self._killed or time.monotonic() >= self._deadline:
            return 0
        return None

    def wait(self, timeout: float | None = None) -> int:
        end = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if end is not None and time.monotonic() >= end:
                raise subprocess.TimeoutExpired(cmd="media-playback", timeout=timeout or 0)
            time.sleep(0.02)
        return 0

    def kill(self) -> None:
        self._killed = True
        _flush_media_player(self._reachy)


def _flush_media_player(reachy: object) -> None:
    """Best-effort: drop any audio still queued in the media player."""
    try:
        media = getattr(reachy, "media", None)
        audio = getattr(media, "audio", None)
        for meth in ("clear_player", "clear_output_buffer"):
            fn = getattr(audio, meth, None)
            if callable(fn):
                fn()
                return
    except Exception:
        log.debug("media flush failed (non-fatal)", exc_info=True)


class MediaAudioSink:
    """Plays TTS by pushing PCM through ``reachy.media`` — one audio owner."""

    def __init__(self, reachy: object) -> None:
        self._reachy = reachy

    def _push(self, wav_path: str | Path) -> float:
        """Load, resample and push the clip. Returns its duration in seconds."""
        samples, src_rate = _load_wav_float32(wav_path)
        # Optional peak normalization (operator toggle; DEFAULT OFF). Applied
        # in-process on the already-decoded float32 PCM — one numpy multiply,
        # no extra file or subprocess — BEFORE resample so the scale is exact.
        from . import normalize as _norm
        if _norm.enabled():
            samples = _norm.peak_normalize(samples, _norm.target())
        duration_s = (len(samples) / src_rate) if src_rate else 0.0
        media = self._reachy.media
        try:
            dst_rate = media.get_output_audio_samplerate()
        except Exception:
            dst_rate = src_rate
        out = _resample_to(samples, src_rate, dst_rate)
        media.push_audio_sample(out)
        return duration_s

    def play_blocking(self, wav_path: str | Path) -> bool:
        try:
            duration_s = self._push(wav_path)
        except Exception:
            log.exception("media play_blocking failed")
            return False
        _mark_own_speech(wav_path, duration_s)
        # Block for the clip's duration so callers that assume play_blocking
        # only returns once audio is done keep that contract.
        time.sleep(duration_s)
        return True

    def play_async(self, wav_path: str | Path) -> PlaybackHandle | None:
        try:
            duration_s = self._push(wav_path)
        except Exception:
            log.exception("media play_async failed")
            return None
        _mark_own_speech(wav_path, duration_s)
        return _MediaPlayback(self._reachy, duration_s)


# --------------------------------------------------------------------------
# Process-global active sink
# --------------------------------------------------------------------------

_sink_lock = threading.Lock()
_sink: AudioSink | None = None


def get_sink() -> AudioSink:
    """The active sink. Defaults to aplay until something registers another."""
    global _sink
    with _sink_lock:
        if _sink is None:
            _sink = AplayAudioSink()
        return _sink


def set_sink(sink: AudioSink) -> None:
    """Register the active sink (the folded app shell sets a MediaAudioSink)."""
    global _sink
    with _sink_lock:
        _sink = sink
    log.info("audio sink set to %s", type(sink).__name__)


def reset_sink() -> None:
    """Revert to the default aplay sink (used by tests + on conv teardown)."""
    global _sink
    with _sink_lock:
        _sink = None
