"""Issue #61 — barge-in and STT gating for the local conversation pipeline.

Pure, dependency-light policy (numpy only) so it is unit-testable without the
conversation-app stack. ``LocalPipelineHandler`` measures each utterance
(duration, speech-frame RMS, whether Reachy was speaking) and asks
:meth:`BargePolicy.decide` what to do:

* ``skip``      — do not transcribe (too quiet, too short to interrupt,
                  debounce, or a 30 s capped utterance that is background);
* ``turn``      — Reachy is idle: start a normal turn;
* ``candidate`` — Reachy is busy (turn running or audio playing): transcribe
                  WITHOUT cancelling the current turn, then
                  :meth:`BargePolicy.accept_transcript` decides whether the
                  words are real enough (>= min words) to interrupt.

Levels are RMS normalised to 0..1 (int16 / 32768), the same scale as the
ambient-noise publisher (``/tmp/reachy-ambient-noise.json``). Thresholds are
the ambient level raised by a dB margin; when that file is missing, stale or
unreadable a fixed fallback ambient is used.

Env knobs (defaults in brackets) — see docs/BARGE_IN.md:

  REACHY_BARGE_ENABLED            [1]    0 = legacy: every utterance interrupts
  REACHY_BARGE_MIN_MS             [1000] min utterance length to interrupt
  REACHY_BARGE_MIN_WORDS          [2]    min transcript words to interrupt
  REACHY_BARGE_MARGIN_DB          [8]    interrupt: speech above ambient by
  REACHY_BARGE_TTS_EXTRA_DB       [6]    extra margin while Reachy is speaking
  REACHY_BARGE_DEBOUNCE_S         [2.0]  at most one interruption per window
  REACHY_BARGE_MERGE_S            [1.5]  merge an utterance into the previous
                                         one if it starts within this gap and
                                         the previous has no transcript yet
  REACHY_BARGE_MERGE_MAX_FIRST_S  [0.9]  only merge if the previous utterance
                                         was shorter than this (a complete
                                         sentence is not cancelled for STT)
  REACHY_STT_MARGIN_DB            [0]    any utterance: skip STT below
                                         ambient + this margin
  REACHY_STT_MIN_RMS              [0.01] absolute floor (skip STT below)
  REACHY_BARGE_FALLBACK_AMBIENT   [0.02] ambient RMS when the file is unusable
  REACHY_BARGE_AMBIENT_STALE_S    [600]  ambient file older than this = stale
  REACHY_STT_CAP_STRICT           [1]    a 30 s capped utterance needs the
                                         strict (interrupt + TTS) threshold
"""

from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

log = logging.getLogger(__name__)

SKIP = "skip"
TURN = "turn"
CANDIDATE = "candidate"


def _env_float(name: str, default: float) -> float:
    try:
        raw = (os.environ.get(name) or "").strip()
        return float(raw) if raw else default
    except ValueError:
        log.warning("%s=%r is not a number — using %s", name, os.environ.get(name), default)
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = (os.environ.get(name) or "").strip().lower()
    if not raw:
        return default
    return raw not in ("0", "false", "no", "off")


def db_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


@dataclass
class BargeConfig:
    enabled: bool = True
    min_ms: float = 1000.0
    min_words: int = 2
    margin_db: float = 8.0
    tts_extra_db: float = 6.0
    debounce_s: float = 2.0
    merge_s: float = 1.5
    merge_max_first_s: float = 0.9
    stt_margin_db: float = 0.0
    stt_min_rms: float = 0.01
    fallback_ambient: float = 0.02
    ambient_stale_s: float = 600.0
    cap_strict: bool = True

    @classmethod
    def from_env(cls) -> "BargeConfig":
        return cls(
            enabled=_env_bool("REACHY_BARGE_ENABLED", True),
            min_ms=max(0.0, _env_float("REACHY_BARGE_MIN_MS", 1000.0)),
            min_words=max(0, int(_env_float("REACHY_BARGE_MIN_WORDS", 2))),
            margin_db=_env_float("REACHY_BARGE_MARGIN_DB", 8.0),
            tts_extra_db=max(0.0, _env_float("REACHY_BARGE_TTS_EXTRA_DB", 6.0)),
            debounce_s=max(0.0, _env_float("REACHY_BARGE_DEBOUNCE_S", 2.0)),
            merge_s=max(0.0, _env_float("REACHY_BARGE_MERGE_S", 1.5)),
            merge_max_first_s=max(0.0, _env_float("REACHY_BARGE_MERGE_MAX_FIRST_S", 0.9)),
            stt_margin_db=_env_float("REACHY_STT_MARGIN_DB", 0.0),
            stt_min_rms=max(0.0, _env_float("REACHY_STT_MIN_RMS", 0.01)),
            fallback_ambient=max(0.0, _env_float("REACHY_BARGE_FALLBACK_AMBIENT", 0.02)),
            ambient_stale_s=max(0.0, _env_float("REACHY_BARGE_AMBIENT_STALE_S", 600.0)),
            cap_strict=_env_bool("REACHY_STT_CAP_STRICT", True),
        )


@dataclass
class UtteranceStats:
    """What the VAD loop measured for one closed utterance."""

    duration_s: float = 0.0
    speech_frames: int = 0
    sq_sum: float = 0.0          # sum of per-frame mean-square (int16 units)
    tts_overlap: bool = False    # Reachy was speaking at start or end
    capped: bool = False         # hit the 30 s utterance cap
    start_ts: float = 0.0        # monotonic, VAD start
    end_ts: float = 0.0          # monotonic, utterance close

    @property
    def level(self) -> float:
        """Speech-frame RMS, normalised 0..1."""
        if self.speech_frames <= 0:
            return 0.0
        return math.sqrt(self.sq_sum / self.speech_frames) / 32768.0

    def merged(self, later: "UtteranceStats") -> "UtteranceStats":
        return UtteranceStats(
            duration_s=self.duration_s + later.duration_s,
            speech_frames=self.speech_frames + later.speech_frames,
            sq_sum=self.sq_sum + later.sq_sum,
            tts_overlap=self.tts_overlap or later.tts_overlap,
            capped=self.capped or later.capped,
            start_ts=self.start_ts,
            end_ts=later.end_ts,
        )

    @classmethod
    def from_pcm(cls, pcm16: bytes, *, frame_bytes: int = 640, now: float | None = None) -> "UtteranceStats":
        """Fallback when the VAD loop did not measure (all frames count)."""
        import numpy as np
        t = time.monotonic() if now is None else now
        st = cls(duration_s=len(pcm16) / 32000.0, start_ts=t, end_ts=t)
        for i in range(0, len(pcm16) - frame_bytes + 1, frame_bytes):
            s = np.frombuffer(pcm16[i:i + frame_bytes], dtype=np.int16).astype(np.float32)
            st.sq_sum += float(np.mean(s * s))
            st.speech_frames += 1
        return st


@dataclass
class Decision:
    action: str
    reason: str
    threshold: float = 0.0
    level: float = 0.0
    ambient: float = 0.0
    ambient_source: str = ""

    def describe(self) -> str:
        return (f"{self.action} ({self.reason}; level={self.level:.4f} "
                f"thr={self.threshold:.4f} ambient={self.ambient:.4f}/{self.ambient_source})")


def read_ambient(path: Path, stale_s: float, now_wall: float | None = None) -> Optional[float]:
    """Room ambient RMS (0..1) from the ambient-noise publisher, or None when
    the file is missing, unreadable, stale or empty. Prefers the 5-min mean
    (robust to a single loud moment), then the 30-min mean, then rms_now."""
    t = time.time() if now_wall is None else now_wall
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        ts = float(d.get("ts") or 0.0)
    except Exception:
        return None
    if ts <= 0 or (stale_s > 0 and t - ts > stale_s):
        return None
    for key in ("rms_5min_avg", "rms_30min_avg", "rms_now"):
        v = d.get(key)
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v > 0 and math.isfinite(v):
            return v
    return None


@dataclass
class BargePolicy:
    cfg: BargeConfig = field(default_factory=BargeConfig)

    def thresholds(self, ambient: float) -> tuple[float, float, float]:
        """(stt, interrupt, strict) thresholds for an ambient level."""
        stt = max(self.cfg.stt_min_rms, ambient * db_gain(self.cfg.stt_margin_db))
        barge = max(stt, ambient * db_gain(self.cfg.margin_db))
        strict = max(barge, ambient * db_gain(self.cfg.margin_db + self.cfg.tts_extra_db))
        return stt, barge, strict

    def decide(self, st: UtteranceStats, *, busy: bool, ambient: Optional[float],
               now: float, last_barge_ts: float) -> Decision:
        amb, src = (ambient, "file") if ambient is not None else (self.cfg.fallback_ambient, "fallback")
        stt_thr, barge_thr, strict_thr = self.thresholds(amb)
        lvl = st.level

        def d(action: str, reason: str, thr: float) -> Decision:
            return Decision(action, reason, thr, lvl, amb, src)

        if not busy:
            if lvl < stt_thr:
                return d(SKIP, "quiet", stt_thr)
            if st.capped and self.cfg.cap_strict and lvl < strict_thr:
                return d(SKIP, "capped-background", strict_thr)
            return d(TURN, "idle", stt_thr)

        thr = strict_thr if (st.tts_overlap or (st.capped and self.cfg.cap_strict)) else barge_thr
        if st.duration_s * 1000.0 < self.cfg.min_ms:
            return d(SKIP, "short-during-turn", thr)
        if lvl < thr:
            return d(SKIP, "quiet-while-speaking" if st.tts_overlap else "quiet-during-turn", thr)
        if self.debounced(now, last_barge_ts):
            return d(SKIP, "debounce", thr)
        return d(CANDIDATE, "loud-enough", thr)

    def debounced(self, now: float, last_barge_ts: float) -> bool:
        return last_barge_ts > 0 and (now - last_barge_ts) < self.cfg.debounce_s

    def accept_transcript(self, transcript: str, *, now: float, last_barge_ts: float) -> tuple[bool, str]:
        from .remote_stt import strip_moss_tags
        from .transcript_hygiene import is_noise_or_filler_transcript
        if is_noise_or_filler_transcript(transcript):
            return False, "noise-or-filler"
        words = len(strip_moss_tags(transcript or "").split())
        if words < max(1, self.cfg.min_words):
            return False, f"few-words({words})"
        if self.debounced(now, last_barge_ts):
            return False, "debounce"
        return True, f"words={words}"

    def should_merge(self, first: UtteranceStats, later: UtteranceStats,
                     *, prev_end: float = 0.0) -> bool:
        """Join a short unfinished fragment with a close follow-up.

        A first utterance that is already long enough to be a complete
        sentence is left running — cancelling it to re-STT the join is what
        made back-to-back clips look like "no response" when STT was slow.
        """
        if self.cfg.merge_s <= 0:
            return False
        if first.duration_s >= self.cfg.merge_max_first_s:
            return False
        gap_ref = first.end_ts or prev_end
        return (later.start_ts - gap_ref) <= self.cfg.merge_s
