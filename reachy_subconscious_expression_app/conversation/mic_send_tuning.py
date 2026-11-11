"""Pipecat mic send CPU knobs and the wake pre-roll catch-up cap (#214).

Every knob is a separate .env flag, parsed strictly (a bad value raises
``ValueError`` naming the variable; nothing falls back silently). With
none set the track uses aiortc's own ``OpusEncoder`` exactly as before.

* ``REACHY_PIPECAT_OPUS_COMPLEXITY`` 0..10: libopus complexity
  (ffmpeg ``compression_level``); unset = libopus default (10).
* ``REACHY_PIPECAT_OPUS_FRAME_MS`` 20|40|60: Opus packet duration; unset = 20.
* ``REACHY_PIPECAT_OPUS_INPUT_16K`` 0|1: feed libopus the 16 kHz mic signal
  instead of the 3x-repeated 48 kHz one (the RTP clock stays 48 kHz, as
  Opus/RTP requires; aiortc offers no 16 kHz PCM codec to negotiate).
* ``REACHY_PIPECAT_PREROLL_CATCHUP_MAX_S`` >0: longest the wake pre-roll
  catch-up may run before the stale backlog is dropped; unset = no cap.
* ``REACHY_PIPECAT_KEEP_SPEECH_BACKLOG`` 0|1 (default 0): the catch-up cap
  and the lag cap drop only quiet frames (plain RMS, no VAD); speech
  backlog is sent at the catch-up rate instead of being dropped.
* ``REACHY_PIPECAT_SPEECH_BACKLOG_MAX_S`` 2..30 (default 12, only valid with
  the flag on): absolute ceiling; past it the oldest speech is dropped
  with a loud warning.
"""

from __future__ import annotations

import fractions
import math
import os
from dataclasses import dataclass
from typing import Any, Optional

ENV_COMPLEXITY = "REACHY_PIPECAT_OPUS_COMPLEXITY"
ENV_FRAME_MS = "REACHY_PIPECAT_OPUS_FRAME_MS"
ENV_INPUT_16K = "REACHY_PIPECAT_OPUS_INPUT_16K"
ENV_CATCHUP_MAX_S = "REACHY_PIPECAT_PREROLL_CATCHUP_MAX_S"
ENV_KEEP_SPEECH = "REACHY_PIPECAT_KEEP_SPEECH_BACKLOG"
ENV_SPEECH_MAX_S = "REACHY_PIPECAT_SPEECH_BACKLOG_MAX_S"
SPEECH_MAX_S_DEFAULT = 12.0
SPEECH_MAX_S_RANGE = (2.0, 30.0)

RTP_RATE = 48000
FRAME_MS_CHOICES = (20, 40, 60)


@dataclass(frozen=True)
class MicSendSettings:
    complexity: Optional[int] = None
    frame_ms: int = 20
    input_16k: bool = False
    catchup_max_s: Optional[float] = None
    keep_speech: bool = False
    speech_max_s: float = SPEECH_MAX_S_DEFAULT

    def is_default_encoder(self) -> bool:
        return self.complexity is None and self.frame_ms == 20 and not self.input_16k


def _raw(name: str) -> Optional[str]:
    v = os.environ.get(name)
    if v is None or v.strip() == "":
        return None
    return v.strip()


def _ascii_int(v: str) -> bool:
    # str.isdigit() also accepts e.g. "\u00b2" and Arabic-Indic digits; .env values must be plain ASCII.
    return v.isascii() and v.isdigit()


def settings() -> MicSendSettings:
    complexity = None
    v = _raw(ENV_COMPLEXITY)
    if v is not None:
        if not _ascii_int(v) or not 0 <= int(v) <= 10:
            raise ValueError(f"{ENV_COMPLEXITY} must be an integer 0..10, got {v!r}")
        complexity = int(v)
    frame_ms = 20
    v = _raw(ENV_FRAME_MS)
    if v is not None:
        if not _ascii_int(v) or int(v) not in FRAME_MS_CHOICES:
            raise ValueError(f"{ENV_FRAME_MS} must be one of {FRAME_MS_CHOICES}, got {v!r}")
        frame_ms = int(v)
    input_16k = False
    v = _raw(ENV_INPUT_16K)
    if v is not None:
        if v not in ("0", "1"):
            raise ValueError(f"{ENV_INPUT_16K} must be 0 or 1, got {v!r}")
        input_16k = v == "1"
    catchup = None
    v = _raw(ENV_CATCHUP_MAX_S)
    if v is not None:
        try:
            f = float(v)
        except ValueError:
            raise ValueError(f"{ENV_CATCHUP_MAX_S} must be seconds > 0, got {v!r}") from None
        if not math.isfinite(f) or f <= 0:
            raise ValueError(f"{ENV_CATCHUP_MAX_S} must be seconds > 0, got {v!r}")
        catchup = f
    keep_speech = False
    v = _raw(ENV_KEEP_SPEECH)
    if v is not None:
        if v not in ("0", "1"):
            raise ValueError(f"{ENV_KEEP_SPEECH} must be 0 or 1, got {v!r}")
        keep_speech = v == "1"
    speech_max = SPEECH_MAX_S_DEFAULT
    v = _raw(ENV_SPEECH_MAX_S)
    if v is not None:
        if not keep_speech:
            raise ValueError(f"{ENV_SPEECH_MAX_S} is set but {ENV_KEEP_SPEECH} is not 1")
        lo, hi = SPEECH_MAX_S_RANGE
        try:
            f = float(v)
        except ValueError:
            raise ValueError(f"{ENV_SPEECH_MAX_S} must be seconds {lo}..{hi}, got {v!r}") from None
        if not math.isfinite(f) or not lo <= f <= hi:
            raise ValueError(f"{ENV_SPEECH_MAX_S} must be seconds {lo}..{hi}, got {v!r}")
        speech_max = f
    return MicSendSettings(complexity, frame_ms, input_16k, catchup, keep_speech, speech_max)


class CatchupCap:
    """Wall-clock limit on one wake pre-roll catch-up (None = no limit)."""

    def __init__(self, max_s: Optional[float]) -> None:
        self.max_s = max_s
        self._started: Optional[float] = None

    def start(self, now: float) -> None:
        if self._started is None:
            self._started = now

    def stop(self) -> None:
        self._started = None

    def expired(self, now: float) -> bool:
        if self.max_s is None or self._started is None:
            return False
        return now - self._started >= self.max_s


class MicOpusEncoder:
    """aiortc ``OpusEncoder`` drop-in with complexity / frame size / 16 kHz input.

    ``encode(frame)`` takes the track's 20 ms 48 kHz mono s16 frame and
    returns ``(payloads, rtp_ts)`` with ``rtp_ts`` on the 48 kHz RTP clock,
    like aiortc's encoder. Same stereo layout and 96 kb/s as aiortc.
    """

    def __init__(self, *, complexity: Optional[int], frame_ms: int, input_16k: bool) -> None:
        from av import AudioResampler, CodecContext

        if frame_ms not in FRAME_MS_CHOICES:
            raise ValueError(f"frame_ms must be one of {FRAME_MS_CHOICES}")
        self.rate = 16000 if input_16k else RTP_RATE
        self.input_16k = input_16k
        c = CodecContext.create("libopus", "w")
        c.bit_rate = 96000
        c.format = "s16"
        c.layout = "stereo"
        c.sample_rate = self.rate
        c.time_base = fractions.Fraction(1, self.rate)
        opts = {"application": "voip", "frame_duration": str(frame_ms)}
        if complexity is not None:
            opts["compression_level"] = str(complexity)
        c.options = opts
        self.codec = c
        self.resampler = AudioResampler(
            format="s16", layout="stereo", rate=self.rate,
            frame_size=self.rate * frame_ms // 1000,
        )
        self.first_packet_pts: Optional[int] = None

    def encode(self, frame: Any, force_keyframe: bool = False):
        if self.input_16k:
            from av import AudioFrame

            src = frame.to_ndarray()
            # The track builds 48 kHz by repeating each 16 kHz sample 3x
            # (pipecat_client.next_frame), so [::3] recovers it exactly.
            low = AudioFrame.from_ndarray(src[:, ::3].copy(), format="s16", layout="mono")
            low.sample_rate = 16000
            low.pts = None if frame.pts is None else frame.pts // 3
            frame = low
        packets = []
        for f in self.resampler.resample(frame):
            packets += self.codec.encode(f)
        if not packets:
            return [], None
        if self.first_packet_pts is None:
            self.first_packet_pts = packets[0].pts
        ts = (packets[0].pts - self.first_packet_pts) * (RTP_RATE // self.rate)
        return [bytes(p) for p in packets], ts


def new_encoder(s: MicSendSettings):
    """aiortc's encoder when no knob is set, else the tuned one."""
    if s.is_default_encoder():
        from aiortc.codecs.opus import OpusEncoder

        return OpusEncoder()
    return MicOpusEncoder(complexity=s.complexity, frame_ms=s.frame_ms, input_16k=s.input_16k)
