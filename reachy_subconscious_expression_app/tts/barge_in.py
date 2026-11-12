"""Host-only cancellable TTS playback (barge-in).

Steals the CLI cancel model from reachy-mini-cli realtime_duplex:

* a _generation counter under a lock
* cancel_playback() bumps generation, drains the mouth queue, then
  best-effort flushes media (clear_player / clear_output_buffer)
* chunks already inside push_audio_sample / GStreamer cannot be
  recalled — the bound is one chunk
* first chunk 0.4 s, then steady 1.0 s
* AEC residual is channel 0 — to_mono SELECTs chunk[:, 0] and
  never reshape(-1) or averages both channels

This module is deliberately unwired. speak() and the motion executor
keep using audio_sink. Do not start a second mic reader: the SDK
get_audio_sample() pipe is single-consumer.

media may be None (dry-run) or a duck-typed robot.media.
Missing methods degrade: skip push, skip flush, still split/cancel.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Iterator

import numpy as np

from .audio_sink import _load_wav_float32, _resample_to

log = logging.getLogger("tts.barge_in")

AEC_CHANNEL = 0
FIRST_CHUNK_S = 0.4
STEADY_CHUNK_S = 1.0

_MOUTH_POLL_S = 0.01
_QUEUE_WAIT_S = 0.05


def to_mono(chunk, channel: int = AEC_CHANNEL):
    """Select one channel. Never reshape(-1). Never mean both."""
    if chunk is None:
        return None
    try:
        arr = np.asarray(chunk, dtype=np.float32)
    except (TypeError, ValueError):
        return None
    if arr.ndim == 0:
        return None
    if arr.ndim == 1:
        return np.ascontiguousarray(arr)
    if arr.ndim != 2:
        return None
    if arr.shape[1] == 0:
        return None
    ch = int(channel)
    # SELECT a column. reshape(-1) would interleave L/R; mean would
    # mix AEC residual with the raw reference. Both are wrong.
    if not (0 <= ch < arr.shape[1]):
        ch = 0
    return np.ascontiguousarray(arr[:, ch])


def split_pcm(
    pcm,
    sample_rate: int,
    first_s: float = FIRST_CHUNK_S,
    steady_s: float = STEADY_CHUNK_S,
) -> Iterator[np.ndarray]:
    """Yield successive 1-D float32 chunks. First shorter, rest steady.

    Never split a sample: lengths are integer sample counts.
    """
    arr = to_mono(pcm)
    if arr is None:
        return
    n = int(arr.shape[0])
    sr = int(sample_rate)
    if n <= 0 or sr <= 0:
        return
    first_n = max(0, int(float(first_s) * float(sr)))
    steady_n = max(1, int(float(steady_s) * float(sr)))
    i = 0
    if first_n > 0:
        j = min(first_n, n)
        yield np.ascontiguousarray(arr[i:j])
        i = j
    while i < n:
        j = min(i + steady_n, n)
        yield np.ascontiguousarray(arr[i:j])
        i = j


def energy_rms(residual) -> float:
    """sqrt(mean(x^2)) on the AEC residual."""
    mono = to_mono(residual, channel=AEC_CHANNEL)
    if mono is None or mono.size == 0:
        return 0.0
    x = np.asarray(mono, dtype=np.float32)
    return float(np.sqrt(np.mean(np.square(x))))


class BargeInPlayer:
    """Chunked, cancellable mouth. Does not own the mic reader."""

    def __init__(
        self,
        media,
        *,
        first_s: float = FIRST_CHUNK_S,
        steady_s: float = STEADY_CHUNK_S,
        aec_channel: int = AEC_CHANNEL,
    ) -> None:
        self._media = media
        self.first_s = float(first_s)
        self.steady_s = float(steady_s)
        self.aec_channel = int(aec_channel)
        self._lock = threading.Lock()
        self._cv = threading.Condition(self._lock)
        self._generation = 0
        self._queue: queue.Queue[tuple[int, np.ndarray, int]] = queue.Queue()
        self._pending = 0
        self._in_flight = False
        self._stop = threading.Event()
        self._dry_pushes: list[np.ndarray] = []
        self._mouth = threading.Thread(
            target=self._mouth_loop,
            name="barge-in-mouth",
            daemon=True,
        )
        self._mouth.start()

    def play_wav(self, wav_path) -> bool:
        """Split a WAV, enqueue chunks, wait until consumed or cancelled.

        Safe from any thread. The mouth thread is the only caller of
        media.push_audio_sample. Returns True iff this generation's
        chunks were all consumed without a cancel.
        """
        try:
            samples, src_rate = _load_wav_float32(wav_path)
        except Exception:
            log.exception("play_wav: failed to load %s", wav_path)
            return False
        samples = to_mono(samples)
        if samples is None:
            return False
        dst_rate = int(src_rate)
        media = self._media
        if media is not None:
            getter = getattr(media, "get_output_audio_samplerate", None)
            if callable(getter):
                try:
                    dst_rate = int(getter() or src_rate)
                except Exception:
                    log.debug(
                        "play_wav: get_output_audio_samplerate failed; "
                        "keeping file rate %s",
                        src_rate,
                        exc_info=True,
                    )
                    dst_rate = int(src_rate)
        try:
            out = _resample_to(samples, int(src_rate), dst_rate)
        except Exception:
            log.exception("play_wav: resample failed")
            return False
        out = to_mono(out)
        if out is None:
            return False
        chunks = list(
            split_pcm(out, dst_rate, first_s=self.first_s, steady_s=self.steady_s)
        )
        if not chunks:
            return True
        with self._cv:
            gen = self._generation
            for ch in chunks:
                self._queue.put((gen, ch, dst_rate))
            self._pending += len(chunks)
        with self._cv:
            while (
                self._pending > 0
                and self._generation == gen
                and not self._stop.is_set()
            ):
                self._cv.wait(timeout=_QUEUE_WAIT_S)
            completed = self._generation == gen and self._pending == 0
        return bool(completed)

    def read_aec(self):
        """One mic read, channel-selected. Does not start a second reader."""
        media = self._media
        if media is None:
            return None
        getter = getattr(media, "get_audio_sample", None)
        if not callable(getter):
            return None
        try:
            raw = getter()
        except Exception:
            log.debug("read_aec: get_audio_sample failed", exc_info=True)
            return None
        return to_mono(raw, channel=self.aec_channel)

    def speaking(self) -> bool:
        with self._lock:
            return bool(
                self._in_flight or self._pending > 0 or not self._queue.empty()
            )

    def cancel_playback(self) -> dict:
        """Bump generation, drain the mouth queue, best-effort media flush."""
        with self._cv:
            self._generation += 1
            drained = 0
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
                drained += 1
                if self._pending > 0:
                    self._pending -= 1
            self._cv.notify_all()
            gen = self._generation
        flushed = self._flush_media()
        log.info(
            "cancel_playback generation=%s drained=%s flushed=%s",
            gen,
            drained,
            flushed,
        )
        return {
            "generation": gen,
            "drained_chunks": drained,
            "flushed": bool(flushed),
        }

    def close(self) -> None:
        """Stop the mouth thread. Does not touch guardian or hardware wake."""
        self._stop.set()
        with self._cv:
            while True:
                try:
                    self._queue.get_nowait()
                except queue.Empty:
                    break
                if self._pending > 0:
                    self._pending -= 1
            self._cv.notify_all()
        if self._mouth.is_alive():
            self._mouth.join(timeout=2.0)

    def _flush_media(self) -> bool:
        media = self._media
        if media is None:
            return False
        targets = [media, getattr(media, "audio", None)]
        for obj in targets:
            if obj is None:
                continue
            for name in ("clear_player", "clear_output_buffer"):
                fn = getattr(obj, name, None)
                if not callable(fn):
                    continue
                try:
                    fn()
                    return True
                except Exception:
                    log.debug(
                        "media flush %s failed (non-fatal)",
                        name,
                        exc_info=True,
                    )
        return False

    def _mouth_loop(self) -> None:
        while not self._stop.is_set():
            try:
                gen, chunk, rate = self._queue.get(timeout=_QUEUE_WAIT_S)
            except queue.Empty:
                continue
            with self._cv:
                if gen != self._generation:
                    if self._pending > 0:
                        self._pending -= 1
                    self._cv.notify_all()
                    continue
                self._in_flight = True
            try:
                self._push_chunk(chunk)
            except Exception:
                log.exception("mouth: push_audio_sample failed")
            # Pace at chunk duration so cancel can skip the rest. A chunk
            # already handed to GStreamer cannot be recalled.
            dur = (float(len(chunk)) / float(rate)) if rate else 0.0
            deadline = time.monotonic() + max(0.0, dur)
            while not self._stop.is_set() and time.monotonic() < deadline:
                with self._cv:
                    if self._generation != gen:
                        break
                time.sleep(_MOUTH_POLL_S)
            with self._cv:
                self._in_flight = False
                if self._pending > 0:
                    self._pending -= 1
                self._cv.notify_all()

    def _push_chunk(self, chunk: np.ndarray) -> None:
        pcm = np.ascontiguousarray(chunk, dtype=np.float32)
        media = self._media
        if media is None:
            self._dry_pushes.append(pcm)
            return
        push = getattr(media, "push_audio_sample", None)
        if not callable(push):
            self._dry_pushes.append(pcm)
            return
        push(pcm)


__all__ = [
    "AEC_CHANNEL",
    "FIRST_CHUNK_S",
    "STEADY_CHUNK_S",
    "to_mono",
    "split_pcm",
    "energy_rms",
    "BargeInPlayer",
]
