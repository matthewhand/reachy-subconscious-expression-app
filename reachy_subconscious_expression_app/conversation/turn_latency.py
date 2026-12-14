"""Streaming sentence chunking and turn-latency telemetry for local conversation."""

from __future__ import annotations

import logging
import re
from typing import Callable, Optional

from . import remote_stt

logger = logging.getLogger("reachy_subconscious_expression_app.conversation.local_pipeline")


class SentenceChunker:
    """Buffers streaming LLM tokens and yields sentence/clause chunks split by punctuation."""

    # Punctuation: . ! ? , \n and Chinese punctuation 。 ！ ？ ， ； :
    PUNCT_SPLIT_REGEX = re.compile(r"([.!?,;\n。！？，；:])")
    # Titles / common shortenings: do not treat the period as a sentence end.
    _ABBREVS = frozenset({
        "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "vs", "etc",
        "st", "inc", "ltd", "no", "fig", "approx", "est", "dept",
    })

    def __init__(self, min_chunk_len: int = 2, max_buffer_chars: int = 120) -> None:
        self.min_chunk_len = min_chunk_len
        self.max_buffer_chars = max_buffer_chars
        self.buffer = ""

    def _word_before(self, punct_idx: int) -> str:
        i = punct_idx - 1
        while i >= 0 and self.buffer[i].isalpha():
            i -= 1
        return self.buffer[i + 1:punct_idx]

    def _hold_punct(self, m: re.Match[str]) -> bool:
        """True when this hit is a decimal, grouping comma, or abbreviation."""
        mark = m.group(1)
        start = m.start()
        at_end = start == len(self.buffer) - 1
        if mark in (".", ","):
            prev_digit = start > 0 and self.buffer[start - 1].isdigit()
            # Hold a trailing "1." until the next token (streamed "1.3")
            # or flush(). A finished "The answer is 3." still leaves via
            # flush() — it is not stuck in the buffer.
            if prev_digit and (at_end or self.buffer[start + 1].isdigit()):
                return True
        if mark == ".":
            word = self._word_before(start).lower()
            if word in self._ABBREVS:
                return True
        return False

    def feed(self, text: str) -> list[str]:
        """Feed a new token delta into the buffer and return any completed chunks."""
        self.buffer += text
        chunks: list[str] = []
        search_from = 0
        while True:
            m = self.PUNCT_SPLIT_REGEX.search(self.buffer, search_from)
            if not m:
                # If buffer is getting too long without punctuation, split at the last space
                if len(self.buffer) > self.max_buffer_chars:
                    last_space = self.buffer.rfind(" ")
                    if last_space > self.min_chunk_len:
                        part = self.buffer[:last_space].strip()
                        self.buffer = self.buffer[last_space:].lstrip()
                        if len(part) >= self.min_chunk_len:
                            chunks.append(part)
                        search_from = 0
                        continue
                break

            # Hold ".3" / "1." / "Dr." until more tokens arrive (issue #149).
            if self._hold_punct(m):
                if m.start() == len(self.buffer) - 1:
                    break
                search_from = m.end()
                continue

            idx = m.end()
            part = self.buffer[:idx].strip()
            self.buffer = self.buffer[idx:].lstrip()
            search_from = 0
            if len(part) >= self.min_chunk_len:
                chunks.append(part)

        return chunks

    def flush(self) -> str:
        """Flush remaining text in buffer at end of stream."""
        res = self.buffer.strip()
        self.buffer = ""
        return res


def _ms(value: float | None) -> str:
    if value is None:
        return "-"
    return str(int(round(value * 1000.0)))


def _obs_bump(name: str) -> None:
    try:
        from ..core import obs_status
        obs_status.bump(name)
    except Exception:
        pass


class TurnLatency:
    """Wall-clock stages from speech-end (turn start) to first TTS audio.

    Journal lines are greppable as ``Local pipeline latency: stage=…`` and
    never include URLs, hosts, or secrets. Issue #155 adds one structured
    ``Local pipeline turn`` summary line per turn.
    """

    def __init__(self, now: Callable[[], float], turn_id: int = 0) -> None:
        self._now = now
        self.turn_id = int(turn_id)
        self.t0 = now()
        self.stt_s: Optional[float] = None
        self.stt_backend: Optional[str] = None
        self.speakers: int = 0
        self.llm_headers_s: Optional[float] = None
        self.llm_ttft_s: Optional[float] = None
        self.llm_total_s: Optional[float] = None
        self.llm_model_id: str = "-"
        self.prompt_tokens: Optional[int] = None
        self.completion_tokens: Optional[int] = None
        self.retry: int = 0
        self.stall_s: Optional[float] = None
        self.tts_first_s: Optional[float] = None
        self.play_start: Optional[float] = None
        self.synth_ms: list[int] = []
        self.audio_s: list[float] = []
        self.tts_engine: str = "-"
        self.tts_voice: str = "-"
        self.tts_seed: str = "-"
        self.preview: str = ""
        self.diarize_speaker: Optional[int] = None
        self.diarize_age_ms: Optional[int] = None
        self.cue_start_s: Optional[float] = None
        self.filler_played_s: Optional[float] = None
        self.first_audio_s: Optional[float] = None
        self.error: Optional[str] = None
        self._obs_recorded = False

    def note_error(self, error: str) -> None:
        """Issue #205: mark this turn failed (shown in the Health pane)."""
        if not self.error:
            self.error = str(error or "error")

    def record_obs(self) -> None:
        """Issue #205: push this turn into the in-memory Health ring once."""
        if getattr(self, "_obs_recorded", False):
            return
        self._obs_recorded = True
        try:
            from ..core import obs_status
            total = self.llm_total_s
            done = obs_status.last_reply_done_mono()
            if done > self.t0 and (self.first_audio_s is not None
                                   or self.tts_first_s is not None):
                total = max(total or 0.0, done - self.t0)
            obs_status.record_turn(
                heard=self.preview, stt_s=self.stt_s, llm_ttft_s=self.llm_ttft_s,
                first_audio_s=(self.first_audio_s if self.first_audio_s is not None
                               else self.tts_first_s),
                total_s=total, error=getattr(self, "error", None),
            )
        except Exception:
            logger.debug("obs turn record failed", exc_info=True)

    def note_diarize(self, speaker_id: int | None, age_ms: int | None) -> None:
        if speaker_id is not None:
            self.diarize_speaker = int(speaker_id)
        if age_ms is not None:
            self.diarize_age_ms = int(age_ms)

    def mark_stt(self, backend: str, speakers: int | None = None) -> None:
        self.stt_s = self._now() - self.t0
        self.stt_backend = backend
        if speakers is not None:
            self.speakers = int(speakers)
        logger.info(
            "Local pipeline latency: stage=stt elapsed=%.2fs backend=%s "
            "label=%s speakers=%s",
            self.stt_s, backend, remote_stt.backend_label(backend),
            self.speakers,
        )

    def mark_llm_headers(self) -> None:
        if self.llm_headers_s is None:
            self.llm_headers_s = self._now() - self.t0

    def mark_llm_ttft(self) -> None:
        if self.llm_ttft_s is not None:
            return
        self.llm_ttft_s = self._now() - self.t0
        if self.llm_headers_s is not None:
            self.stall_s = max(0.0, self.llm_ttft_s - self.llm_headers_s)
        logger.info(
            "Local pipeline latency: stage=llm_ttft elapsed=%.2fs",
            self.llm_ttft_s,
        )

    def mark_llm_total(self) -> None:
        self.llm_total_s = self._now() - self.t0
        if self.stall_s is None:
            if self.llm_ttft_s is None:
                self.stall_s = self.llm_total_s
            elif self.llm_headers_s is not None:
                self.stall_s = max(0.0, self.llm_ttft_s - self.llm_headers_s)

    def mark_tts_first(self) -> None:
        if self.tts_first_s is not None:
            return
        self.tts_first_s = self._now() - self.t0
        if self.play_start is None:
            self.play_start = self._now()
        logger.info(
            "Local pipeline latency: stage=tts_first_chunk elapsed=%.2fs "
            "stt=%s llm_ttft=%s backend=%s",
            self.tts_first_s,
            f"{self.stt_s:.2f}s" if self.stt_s is not None else "n/a",
            f"{self.llm_ttft_s:.2f}s" if self.llm_ttft_s is not None else "n/a",
            self.stt_backend or "n/a",
        )

    def mark_cue_start(self) -> None:
        if getattr(self, "cue_start_s", None) is not None:
            return
        self.cue_start_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=cue_start elapsed=%.2fs",
            self.cue_start_s,
        )

    def mark_filler_played(self) -> None:
        if getattr(self, "filler_played_s", None) is not None:
            return
        self.filler_played_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=filler_played elapsed=%.2fs",
            self.filler_played_s,
        )

    def mark_first_audio(self) -> None:
        if getattr(self, "first_audio_s", None) is not None:
            return
        self.first_audio_s = self._now() - self.t0
        logger.info(
            "Local pipeline latency: stage=first_audio elapsed=%.2fs",
            self.first_audio_s,
        )
        self.mark_tts_first()

    def note_sentence(self, *, synth_ms: float, audio_s: float,
                      engine: str = "", voice: str = "", seed=None) -> None:
        self.synth_ms.append(int(round(synth_ms)))
        self.audio_s.append(float(audio_s))
        if engine:
            self.tts_engine = str(engine)
        if voice:
            self.tts_voice = str(voice)
        if seed is not None and seed != "":
            self.tts_seed = str(seed)

    def emit(self) -> None:
        self.record_obs()
        synth = ",".join(str(v) for v in self.synth_ms) if self.synth_ms else "-"
        audio = ",".join(f"{v:.2f}" for v in self.audio_s) if self.audio_s else "-"
        logger.info(
            "Local pipeline turn turn_id=%s t_speech_end=%.3f stt_ms=%s "
            "backend=%s speakers=%s llm_headers_ms=%s llm_ttft_ms=%s "
            "llm_total_ms=%s model_id=%s prompt_tokens=%s completion_tokens=%s "
            "retry=%d stall_ms=%s synth_ms=%s "
            "audio_s=%s play_start=%s tts=%s voice=%s seed=%s "
            "diarize_speaker=%s diarize_age_ms=%s preview=%s",
            self.turn_id,
            self.t0,
            _ms(self.stt_s),
            self.stt_backend or "-",
            self.speakers,
            _ms(self.llm_headers_s),
            _ms(self.llm_ttft_s),
            _ms(self.llm_total_s),
            self.llm_model_id or "-",
            "-" if self.prompt_tokens is None else str(self.prompt_tokens),
            "-" if self.completion_tokens is None else str(self.completion_tokens),
            self.retry,
            _ms(self.stall_s),
            synth,
            audio,
            f"{self.play_start:.3f}" if self.play_start is not None else "-",
            self.tts_engine,
            self.tts_voice,
            self.tts_seed,
            "-" if self.diarize_speaker is None else str(self.diarize_speaker),
            "-" if self.diarize_age_ms is None else str(self.diarize_age_ms),
            self.preview or "-",
        )
