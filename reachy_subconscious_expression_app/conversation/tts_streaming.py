"""TTS worker and audio-streaming mixin extracted from conversation/local_pipeline.py."""

from __future__ import annotations

import asyncio
import os
import wave
from typing import Optional

_PLAYBACK_SLACK_S = 0.3
_PLAYBACK_WAIT_CAP_S = 10.0


def _lp():
    from . import local_pipeline
    return local_pipeline


class _TtsStreamingMixin:
    """Sentence-level TTS synthesis and playback queue tracking."""

    async def _tts_worker(self, sentence_queue: asyncio.Queue[Optional[str]],
                          gen: Optional[int] = None,
                          directive: Optional[str] = None) -> None:
        """Synthesize sentences sequentially to maintain contiguous audio ordering.

        ``directive`` is set when the turn was an internal cue (for example
        the wave hello). A sentence that restates that cue is not spoken and
        is logged as a warning.
        """
        lp = _lp()
        from .directive_echo import restates_directive

        def _is_cue_echo(text: str) -> bool:
            if not restates_directive(text, directive):
                return False
            lp.logger.warning(
                "Reply restated the internal cue; not speaking it: %r",
                text[:160],
            )
            return True
        # Per-turn sanitizer: do not reset self._speech_sanitizer (that
        # races the next _run_llm_and_tts). Signature of _stream_tts_sentence
        # stays (sentence, gen=) so test doubles keep working.
        san = lp.SpeechTextSanitizer()
        self._tts_turn_sanitizer = san
        try:
            while True:
                sentence = await sentence_queue.get()
                if sentence is None:
                    leftover = san.flush().text
                    sentence_queue.task_done()
                    if (leftover and self._is_current_gen(gen)
                            and not _is_cue_echo(leftover)):
                        try:
                            if gen is None:
                                await self._stream_tts_sentence(leftover)
                            else:
                                await self._stream_tts_sentence(leftover, gen=gen)
                        except asyncio.CancelledError:
                            raise
                        except Exception as e:
                            lp.logger.error("Error synthesizing leftover sentence %r: %s",
                                            leftover, e)
                    break
                if not self._is_current_gen(gen):
                    # Superseded by a barge-in: stop synthesising this turn.
                    sentence_queue.task_done()
                    break
                if _is_cue_echo(sentence):
                    sentence_queue.task_done()
                    continue
                try:
                    if gen is None:
                        await self._stream_tts_sentence(sentence)
                    else:
                        await self._stream_tts_sentence(sentence, gen=gen)
                except asyncio.CancelledError:
                    sentence_queue.task_done()
                    raise
                except Exception as e:
                    lp.logger.error("Error synthesizing sentence %r: %s", sentence, e)
                finally:
                    sentence_queue.task_done()
        finally:
            if getattr(self, "_tts_turn_sanitizer", None) is san:
                self._tts_turn_sanitizer = None

        # Let head wobbler settle after audio finishes
        if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
            try:
                self.deps.head_wobbler.request_reset_after_current_audio()
            except Exception:
                pass
        elif self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
            try:
                self.deps.movement_manager.set_speech_offsets((0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
            except Exception:
                pass

    def _default_speech_target(self):
        """The robot-wide audio.cpp-hub target this handler was built with."""
        lp = _lp()
        from ..tts.network_config import network_seed, network_voice
        return lp.SpeechTarget(
            provider=lp.pipeline_map.TTS_AUDIOCPP,
            url=self._tts_url,
            key=os.environ.get("REACHY_TTS_NETWORK_KEY") or os.environ.get("LOCAL_TTS_KEY"),
            model=self._tts_model,
            voice=network_voice(),
            seed=network_seed(),
        )

    async def _wait_for_queued_playback(self) -> None:
        """Block until queued PCM should have left the speaker (issue #149).

        ``_tts_play_until`` is a monotonic clock of queued audio. Sleep
        until that instant plus a short slack, capped so a stuck clock
        cannot hang the turn. Barge-in cancels this wait and the finally
        block still discards a deferred Sleep.
        """
        lp = _lp()
        deadline = float(getattr(self, "_tts_play_until", 0.0) or 0.0)
        if deadline <= 0:
            return
        remain = min(
            lp._PLAYBACK_WAIT_CAP_S,
            max(0.0, deadline + lp._PLAYBACK_SLACK_S - self._now()),
        )
        try:
            if remain > 0:
                await asyncio.sleep(remain)
        finally:
            self._set_reply_playback(False)

    def _reset_speech_sanitizer(self) -> None:
        lp = _lp()
        self._speech_sanitizer = lp.SpeechTextSanitizer()

    def _prepare_speech_chunk(self, sentence: str) -> str:
        """Sanitize one streamed sentence, holding split markdown markers."""
        lp = _lp()
        san = getattr(self, "_tts_turn_sanitizer", None)
        if san is None:
            san = lp.SpeechTextSanitizer()
        return san.feed(sentence or "").text

    def _flush_speech_chunk(self) -> str:
        san = getattr(self, "_tts_turn_sanitizer", None)
        if san is None:
            return ""
        return san.flush().text

    async def _stream_tts_sentence(self, sentence: str, gen: Optional[int] = None) -> None:
        """Synthesise one sentence on the live wake-word's TTS target.

        The target comes from ``wakewords.pipeline_map`` (persona == wake id):
        audio.cpp-hub by default, or openai-f5-tts. An F5 failure that happens
        before any audio was queued falls back to the hub for this sentence and
        parks F5 for a minute, so a powered-off GPU PC costs one timeout.
        """
        lp = _lp()
        try:
            from ..core import obs_status
            obs_status.note_reply_text(f"{sentence} ", "local")
        except Exception:
            pass
        sentence = lp.remote_stt.sanitize_tts_speaker_labels(
            lp.normalize_tts_text(self._prepare_speech_chunk(sentence)))
        if not sentence or not lp.is_speakable_tts_text(sentence):
            return
        if not self._playback_allowed():
            lp.logger.info("Local pipeline TTS: playback blocked (sleep/estop/lock)")
            return
        await self._yield_think_filler()
        targets = lp.speech_targets(
            lp.pipeline_map.current_pipeline(), self._default_speech_target(), self._f5_health,
        )
        try:
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import filter_http_targets, key_for_url, tts_targets
            if scope_now() == "device":
                targets = []
            proxy_tts = tts_targets() if targets else []
            if proxy_tts:
                from ..tts.speech_target import SpeechTarget
                from ..wakewords import pipeline_map as _pmap
                pref: list = []
                for t in proxy_tts:
                    pref.append(SpeechTarget(
                        provider=_pmap.TTS_AUDIOCPP,
                        url=t.url,
                        key=key_for_url(
                            t.url,
                            os.environ.get("REACHY_TTS_NETWORK_KEY")
                            or os.environ.get("LOCAL_TTS_KEY")
                            or "",
                        ) or None,
                        model=t.model,
                        voice=t.voice or None,
                    ))
                seen = {getattr(x, "url", None) for x in pref}
                targets = pref + [x for x in targets if getattr(x, "url", None) not in seen]
            targets = filter_http_targets("tts", targets)
        except Exception:
            pass
        if not targets:
            lp.logger.info("Local pipeline TTS: no allowed HTTP target (scope); onboard")
            await self._stream_tts_onboard(sentence, gen)
            return
        last_exc: Optional[BaseException] = None
        for i, target in enumerate(targets):
            try:
                t_synth = self._now()
                await self._stream_tts_to(sentence, gen, target)
                if self._turn_lat is not None:
                    play_sr = target.sample_rate or self.SAMPLE_RATE
                    samples = float(getattr(self, "_tts_play_samples", 0) or 0)
                    self._turn_lat.note_sentence(
                        synth_ms=(self._now() - t_synth) * 1000.0,
                        audio_s=samples / float(play_sr or self.SAMPLE_RATE),
                        engine=target.provider,
                        voice=target.voice or "",
                        seed=target.seed,
                    )
            except asyncio.CancelledError:
                raise
            except Exception as e:
                last_exc = e
                is_f5 = target.provider == lp.pipeline_map.TTS_F5
                if is_f5:
                    self._f5_health.failed(f"{type(e).__name__}: {e}"[:200])
                if getattr(self, "_tts_play_bytes", 0) == 0 and i + 1 < len(targets):
                    lp.logger.warning(
                        "TTS target %s failed (%s: %s); falling back to %s",
                        target.provider, type(e).__name__, e, targets[i + 1].provider,
                    )
                    continue
                raise
            else:
                if target.provider == lp.pipeline_map.TTS_F5:
                    self._f5_health.ok()
                return
        if last_exc is not None:  # pragma: no cover - loop always returns/raises
            raise last_exc

    async def _stream_tts_onboard(self, sentence: str, gen: Optional[int] = None) -> None:
        """Espeak when HTTP TTS is out of scope. Never opens sockets.

        Piper can pull voices from Hugging Face on first use, so device
        scope stays on espeak (already on the Pi, no outbound).
        """
        lp = _lp()
        sentence = (sentence or "").strip()
        if not sentence:
            return
        try:
            from ..tts.engines import EspeakEngine
            wav = EspeakEngine().synthesize_to_wav(sentence)
        except Exception:
            lp.logger.info("Local pipeline TTS: onboard espeak unavailable")
            return
        if wav is None:
            lp.logger.info("Local pipeline TTS: onboard espeak produced no wav")
            return
        try:
            with wave.open(str(wav), "rb") as wf:
                sr = int(wf.getframerate() or self.SAMPLE_RATE)
                pcm = wf.readframes(wf.getnframes())
        except Exception:
            lp.logger.info("Local pipeline TTS: onboard wav unreadable")
            return
        if len(pcm) < 2:
            return
        pcm_chunk = lp.np.frombuffer(pcm, dtype=lp.np.int16).reshape(1, -1)
        if not self._is_current_gen(gen):
            return
        lp.mark_conversation_activity()
        await self.output_queue.put((sr, pcm_chunk))
        n = int(pcm_chunk.size)
        self._note_tts_queued(n, sr)
        self._tts_play_bytes = n * 2
        self._tts_play_samples = n

    async def _stream_tts_to(self, sentence: str, gen: Optional[int],
                             target) -> None:
        """Stream ``sentence`` from ``target`` and push PCM frames into the output queue."""
        lp = _lp()
        sentence = sentence.strip()
        lp.logger.info("Local pipeline TTS synthesizing via %s: %r", target.provider, sentence)
        self._tts_play_bytes = 0
        self._tts_play_samples = 0
        play_sr = target.sample_rate or self.SAMPLE_RATE

        instructions = (
            os.environ.get("REACHY_TTS_NETWORK_INSTRUCTIONS")
            or os.environ.get("LOCAL_TTS_INSTRUCTIONS")
        )
        payload = target.payload(sentence, instructions)
        tts_headers = target.headers()

        async with self._http_client.stream(
            "POST", target.url, headers=tts_headers, json=payload,
            timeout=lp.httpx.Timeout(10.0, connect=5.0, read=target.first_byte_timeout_s),
        ) as response:
            if response.status_code != 200:
                err_body = await response.aread()
                raise RuntimeError(
                    f"TTS request failed ({response.status_code}): {err_body.decode('utf-8', 'replace')[:200]}"
                )

            header_parsed = False
            raw_pcm_mode = False
            raw_buffer = bytearray()
            # Bare int16 PCM carries no rate: trust X-Sample-Rate (openai-f5-tts
            # sends 16 kHz), then the target's known rate, then the pipeline rate.
            resp_headers = getattr(response, "headers", None) or {}
            sample_rate = target.sample_rate or self.SAMPLE_RATE
            try:
                hdr_sr = int(resp_headers.get("x-sample-rate") or 0)
            except (TypeError, ValueError, AttributeError):
                hdr_sr = 0
            if hdr_sr in lp._PCM_RATES:
                sample_rate = hdr_sr
                play_sr = hdr_sr
            # Decide WAV vs raw PCM after we have enough bytes (or stream ends).
            content_type = (resp_headers.get("content-type") or "").lower()
            prefer_raw = "wav" not in content_type and (
                "pcm" in content_type or "octet-stream" in content_type
                or "l16" in content_type
            )

            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                raw_buffer.extend(chunk)

                if not header_parsed and not raw_pcm_mode:
                    done, sr = lp._try_strip_wav_header(raw_buffer)
                    if done:
                        header_parsed = True
                        if sr:
                            sample_rate = sr
                            play_sr = sr
                    elif prefer_raw and len(raw_buffer) >= 4:
                        # Hub returned raw int16 PCM (no RIFF header).
                        raw_pcm_mode = True
                        header_parsed = True
                    elif len(raw_buffer) >= 12 and not (
                        raw_buffer.startswith(b"RIFF") and raw_buffer[8:12] == b"WAVE"
                    ):
                        # Not a WAV — treat as raw PCM at the pipeline rate.
                        raw_pcm_mode = True
                        header_parsed = True
                    else:
                        # Incomplete WAV header — keep buffering.
                        continue

                # Parse 16-bit PCM frames
                n_samples = len(raw_buffer) // 2
                if n_samples > 0:
                    valid_bytes = n_samples * 2
                    pcm_bytes = bytes(raw_buffer[:valid_bytes])
                    del raw_buffer[:valid_bytes]

                    pcm_chunk = lp.np.frombuffer(pcm_bytes, dtype=lp.np.int16).reshape(1, -1)

                    # Trigger head_wobbler or speech offsets
                    if self.deps and getattr(self.deps, "head_wobbler", None) is not None:
                        try:
                            self.deps.head_wobbler.feed_pcm(pcm_chunk, sample_rate)
                        except Exception:
                            pass
                    elif self.deps and hasattr(self.deps, "movement_manager") and self.deps.movement_manager:
                        try:
                            rms = float(lp.np.sqrt(lp.np.mean(pcm_chunk.astype(lp.np.float32) ** 2)))
                            pitch = -0.04 * min(1.0, rms / 4000.0)
                            self.deps.movement_manager.set_speech_offsets((0.0, 0.0, 0.0, 0.0, pitch, 0.0))
                        except Exception:
                            pass

                    if not self._is_current_gen(gen):
                        return  # barge-in: drop the rest of this sentence
                    lp.mark_conversation_activity()
                    await self.output_queue.put((sample_rate, pcm_chunk))
                    # Observability: prove PCM reached the play path (bytes +
                    # duration of this chunk). Cumulative per-sentence below.
                    n = int(pcm_chunk.size)
                    self._note_tts_queued(n, sample_rate)
                    self._tts_play_bytes = getattr(self, "_tts_play_bytes", 0) + n * 2
                    self._tts_play_samples = getattr(self, "_tts_play_samples", 0) + n

            # Stream ended: if we never saw a WAV header but still hold bytes,
            # play them as raw PCM (hub often streams bare int16).
            if not header_parsed and len(raw_buffer) >= 2:
                done, sr = lp._try_strip_wav_header(raw_buffer)
                if done and sr:
                    sample_rate = sr
                    play_sr = sr
                n_samples = len(raw_buffer) // 2
                if n_samples > 0:
                    pcm_bytes = bytes(raw_buffer[: n_samples * 2])
                    pcm_chunk = lp.np.frombuffer(pcm_bytes, dtype=lp.np.int16).reshape(1, -1)
                    if not self._is_current_gen(gen):
                        return
                    lp.mark_conversation_activity()
                    await self.output_queue.put((sample_rate, pcm_chunk))
                    n = int(pcm_chunk.size)
                    self._note_tts_queued(n, sample_rate)
                    self._tts_play_bytes = getattr(self, "_tts_play_bytes", 0) + n * 2
                    self._tts_play_samples = getattr(self, "_tts_play_samples", 0) + n

        dur = self._tts_play_samples / float(play_sr or self.SAMPLE_RATE)
        lp.logger.info(
            "Local pipeline TTS queued for play: %d PCM bytes (%.2fs @ %d Hz) for %r",
            self._tts_play_bytes, dur, int(play_sr or self.SAMPLE_RATE), sentence,
        )
        if self._tts_play_bytes == 0:
            lp.logger.warning(
                "Local pipeline TTS produced no PCM for %r — speaker will be silent",
                sentence,
            )

    def _set_reply_playback(self, active: bool) -> None:
        lp = _lp()
        if lp.barge_signal is None:
            return
        try:
            lp.barge_signal.set_reply_playback(active)
        except Exception:
            pass

    def _note_tts_queued(self, n_samples: int, sample_rate: int) -> None:
        """Issue #61: track when the queued reply audio will finish playing."""
        try:
            if self._turn_lat is not None:
                self._turn_lat.mark_tts_first()
            self._stop_think_cue("first_audio")
            now = self._now()
            base = max(getattr(self, "_tts_play_until", 0.0), now)
            self._tts_play_until = base + n_samples / float(sample_rate or self.SAMPLE_RATE)
            self._set_reply_playback(True)
        except Exception:
            pass
