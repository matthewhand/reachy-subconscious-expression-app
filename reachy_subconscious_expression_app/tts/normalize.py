"""Peak audio normalization — operator toggle, DEFAULT OFF.

Some TTS engines emit quiet, un-normalized audio while others come out near
full-scale, so switching engine changes perceived loudness sharply. Measured
on this unit: supertonic peaks at ~41% full-scale (~4% RMS) where piper peaks
at 100% (~18% RMS) — supertonic is roughly a quarter as loud at the same ALSA
volume. This module adds an optional peak-normalization pass applied at the
single audio-sink choke point (``tts.audio_sink``): every TTS clip — any
engine, both the blocking and async play paths — is scaled so its loudest
sample hits ``target`` of full-scale just before playback.

In-process + numpy only — no ffmpeg/sox dependency and no subprocess. On the
live folded-app path (``MediaAudioSink``) the sink already holds the decoded
float32 PCM, so normalization is a single numpy multiply with no extra file.
On the standalone ``AplayAudioSink`` path (which hands a WAV straight to
``aplay``) :func:`normalized_wav_file` writes a peak-normalized sibling WAV,
cached by name+target so repeats are free.

DEFAULT OFF so behaviour is unchanged until an operator turns it on. One
persistent config (survives reboot): ``{"enabled": bool, "target": float}``.
The sink re-reads it live per clip, so a toggle takes effect on the next
utterance with no restart.

Env override of the file path: ``REACHY_TTS_NORMALIZE_FILE``.
"""

from __future__ import annotations

import json
import logging
import os
import wave
from pathlib import Path

from ..core.state_paths import persistent_path

log = logging.getLogger("tts.normalize")

# DEFAULT OFF — playback loudness is unchanged unless an operator turns it on.
DEFAULT_ENABLED = False
# Target peak as a fraction of full-scale. 0.95 leaves a hair of headroom so
# the scale never clips even with floating-point rounding.
DEFAULT_TARGET = 0.95

NORMALIZE_FILE: Path = persistent_path("REACHY_TTS_NORMALIZE_FILE", "tts-normalize")


def _read() -> tuple[bool, float]:
    """(enabled, target) from the persistent file, or the defaults.

    Any malformed/missing file reads back as the defaults (normalization OFF)
    so a corrupt config can never distort or mute playback."""
    try:
        d = json.loads(NORMALIZE_FILE.read_text())
        enabled = bool(d["enabled"])
        target = float(d["target"])
    except (FileNotFoundError, OSError, ValueError, TypeError, KeyError):
        return DEFAULT_ENABLED, DEFAULT_TARGET
    if not (0.0 < target <= 1.0):
        target = DEFAULT_TARGET
    return enabled, target


def config() -> tuple[bool, float]:
    """Return ``(enabled, target)``. Cheap — read once per clip."""
    return _read()


def enabled() -> bool:
    """Whether peak normalization is on (default False)."""
    return _read()[0]


def target() -> float:
    """Target peak as a fraction of full-scale (default 0.95)."""
    return _read()[1]


def set_config(*, enabled: bool | None = None, target: float | None = None) -> bool:
    """Persist the normalization config (atomic). Returns success.

    Omitted keys keep their current persisted value. ``target`` must be in
    ``(0, 1]``. A bad request is rejected (False), leaving the prior file
    untouched. The sink picks the change up on its next read.
    """
    cur_enabled, cur_target = _read()
    try:
        en = bool(enabled) if enabled is not None else cur_enabled
        tgt = float(target) if target is not None else cur_target
    except (TypeError, ValueError):
        return False
    if not (0.0 < tgt <= 1.0):
        return False
    p = NORMALIZE_FILE
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as _f:
            _f.write(json.dumps({"enabled": en, "target": tgt}))
            _f.flush()
            os.fsync(_f.fileno())
        os.replace(tmp, p)
        log.info("audio-normalize config set: enabled=%s target=%s", en, tgt)
        return True
    except OSError:
        log.warning("normalize set_config write to %s failed", p, exc_info=True)
        return False


def peak_normalize(samples: "object", tgt: float | None = None) -> "object":
    """Scale float32 ``samples`` so their peak magnitude is ``tgt`` of full-scale.

    Pure + allocation-light: one max, one multiply, one clip. Silence (an
    all-zero or empty buffer) is returned unchanged — there is nothing to
    scale and we must never divide by zero. The result is clipped to
    ``[-1, 1]`` as belt-and-braces against floating-point overshoot.
    """
    import numpy as np

    if tgt is None:
        tgt = DEFAULT_TARGET
    if samples is None:
        return samples
    arr = np.asarray(samples, dtype=np.float32)
    if arr.size == 0:
        return arr
    peak = float(np.max(np.abs(arr)))
    if peak <= 0.0:
        return arr  # silence — nothing to scale
    scaled = arr * (float(tgt) / peak)
    return np.clip(scaled, -1.0, 1.0).astype(np.float32)


def normalized_wav_file(src: str | Path, tgt: float | None = None) -> Path:
    """Return a peak-normalized 16-bit WAV beside ``src`` (cached by name+target).

    Used by the file-based ``AplayAudioSink`` path. Only 16-bit PCM is
    rewritten (every engine here emits 16-bit); any other sample width is
    returned unchanged so an exotic clip is never corrupted. The cached
    sibling is named ``<stem>.norm<pct><suffix>`` so a repeat play is a cheap
    ``exists()`` hit, and it matches the ``*.wav`` glob the TTS cache-budget
    sweep already evicts.
    """
    import numpy as np

    if tgt is None:
        tgt = DEFAULT_TARGET
    src = Path(src)
    out = src.with_suffix(f".norm{int(round(tgt * 100))}{src.suffix}")
    if out.exists():
        return out
    with wave.open(str(src), "rb") as w:
        rate = w.getframerate()
        n_channels = w.getnchannels()
        sampwidth = w.getsampwidth()
        frames = w.readframes(w.getnframes())
    if sampwidth != 2:
        return src  # only 16-bit PCM is rewritten
    data = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    norm = peak_normalize(data, tgt)
    pcm = (np.clip(norm, -1.0, 1.0) * 32767.0).astype(np.int16)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(n_channels)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return out
