"""Speech-to-text mixin extracted from conversation/local_pipeline.py."""

from __future__ import annotations

import asyncio
import io
import os
import wave
from typing import Callable, Optional


def _lp():
    from . import local_pipeline
    return local_pipeline


class _SttClientMixin:
    """Onboard and remote HTTP STT transcription helpers for LocalPipelineHandler."""

    @staticmethod
    def _pcm_to_wav(pcm_data: bytes, sample_rate: int = 16000, num_channels: int = 1, sampwidth: int = 2) -> bytes:
        """Encode raw PCM bytes into WAV bytes."""
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(num_channels)
            wf.setsampwidth(sampwidth)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_data)
        return buf.getvalue()

    async def _transcribe_audio(self, wav_bytes: bytes, gen: Optional[int] = None,
                                is_current: Optional[Callable[[], bool]] = None) -> str:
        """Transcribe one utterance per ``LOCAL_STT_MODE``.

        ``auto`` (default): remote primary first (split connect/read
        timeout), then the Whisper fallback URL. On-board tiny.en is not
        in the live chat chain. ``onboard``: never touch the network.
        ``remote``: HTTP only.

        Leading/trailing silence is trimmed (issue #121) before any backend
        sees the clip. An all-silent clip returns empty text and skips STT.
        """
        lp = _lp()
        trimmed = lp.remote_stt.trim_silence_wav(wav_bytes)
        if not trimmed:
            lp.logger.info("Local pipeline STT: silent clip — skipped")
            return ""
        wav_bytes = trimmed
        mode = lp.onboard_stt.stt_mode()
        backend = "none"
        result = ""
        t0 = lp.time.monotonic()
        if mode == "onboard":
            text = await self._transcribe_onboard(
                wav_bytes, gen=gen, is_current=is_current)
            backend = "onboard"
            result = text or ""
        else:
            result = await self._transcribe_remote(wav_bytes)
            backend = getattr(self, "_last_stt_backend", None) or "primary"
        result = lp.remote_stt.polish_transcript(result or "")
        elapsed = lp.time.monotonic() - t0
        label = lp.remote_stt.backend_label(backend)
        lp.logger.info(
            "Local pipeline STT: backend=%s label=%s elapsed=%.2fs chars=%d",
            backend, label, elapsed, len(result),
        )
        if self._turn_lat is not None:
            self._turn_lat.mark_stt(
                backend, speakers=lp.remote_stt.speaker_count(result))
        return result

    async def _transcribe_onboard(self, wav_bytes: bytes, gen: Optional[int] = None,
                                  is_current: Optional[Callable[[], bool]] = None) -> Optional[str]:
        """On-board STT; None when unavailable/failed (caller may fall back).

        Issue #56 (C7): the worker thread cannot be cancelled, so the model
        serialises transcriptions (one at a time on the Pi's 4 cores) and an
        utterance superseded by a barge-in while it waits is skipped."""
        lp = _lp()
        try:
            with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
                rate = wf.getframerate()
                pcm = wf.readframes(wf.getnframes())
            return await asyncio.to_thread(
                lp.onboard_stt.shared().transcribe_pcm16, pcm, rate,
                is_current=is_current or (lambda: self._is_current_gen(gen)))
        except Exception as e:
            lp.logger.warning("On-board STT failed: %s", e, exc_info=True)
            return None

    async def _transcribe_remote(self, wav_bytes: bytes) -> str:
        """Single-flight remote STT: a newer barge-in drops the older POST."""
        self._stt_flight_seq += 1
        seq = self._stt_flight_seq
        prev = self._stt_flight_task
        if prev is not None and not prev.done():
            prev.cancel()
            try:
                await prev
            except (asyncio.CancelledError, Exception):
                pass
        task = asyncio.create_task(self._transcribe_remote_http(wav_bytes))
        self._stt_flight_task = task
        try:
            text = await task
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            if seq != self._stt_flight_seq:
                return ""
            raise
        if seq != self._stt_flight_seq:
            return ""
        return text

    async def _transcribe_remote_http(self, wav_bytes: bytes) -> str:
        """Transcribe WAV via primary then fallback LAN STT.

        Primary uses a split httpx timeout (short connect, long read) so a
        connected MOSS request is not cut at 2 s. Fallback only after a
        connect error or a real read timeout — never while the primary
        request is still in flight. Fallback models share one deadline.
        Transcript polish is applied once by ``_transcribe_audio``.
        """
        lp = _lp()
        self._last_stt_backend = "primary"
        if self._http_client is None or getattr(self._http_client, "is_closed", False) is True:
            self._http_client = lp.httpx.AsyncClient(
                timeout=lp.httpx.Timeout(connect=5.0, read=30.0, write=10.0, pool=10.0)
            )

        headers = lp.remote_stt.lan_stt_headers()
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}
        stt_posts: list[tuple[str, str, dict]] = []
        if self._stt_url:
            stt_posts.append(
                (self._stt_url, lp.remote_stt.remote_model(), headers)
            )
        elif not (
            os.environ.get("LOCAL_STT_URL")
            or os.environ.get("LOCAL_STT_PRIMARY")
        ):
            lp.logger.info("LOCAL_STT_URL not configured; skip remote primary STT")
        try:
            from ..core.processing_scope import current as scope_now
            from ..core.processing_scope import is_proxy_url, proxy_key, stt_targets
            scoped = stt_targets()
            if scoped:
                stt_posts = []
                key = proxy_key()
                for t in scoped:
                    h = headers
                    # Proxy key only for the proxy host; other STT keeps
                    # its existing headers.
                    if key and is_proxy_url(t.url):
                        h = dict(headers)
                        h["Authorization"] = f"Bearer {key}"
                    stt_posts.append((t.url, t.model, h))
            elif scope_now() == "lan":
                from ..core.processing_scope import allows_url
                if not allows_url("stt", self._stt_url):
                    stt_posts = []
        except Exception:
            pass

        # 1. Primary STT (proxy first in lan when configured)
        for stt_url, stt_model, stt_headers in stt_posts:
            try:
                resp = await self._http_client.post(
                    stt_url, headers=stt_headers, files=files,
                    data={"model": stt_model},
                    timeout=lp.remote_stt.primary_httpx_timeout(),
                )
                if resp.status_code == 200:
                    text = resp.json().get("text", "") or ""
                    if text:
                        self._last_stt_backend = "primary"
                        return text
                else:
                    lp.logger.warning(
                        "Primary STT returned HTTP %d: %s",
                        resp.status_code,
                        resp.text[:120],
                    )
            except asyncio.CancelledError:
                raise
            except (lp.httpx.ConnectError, lp.httpx.ReadTimeout) as e:
                lp.logger.warning(
                    "Primary STT failed (%s); attempting fallback",
                    type(e).__name__,
                )
            except Exception as e:
                lp.logger.warning(
                    "Primary STT failed (%s); attempting fallback",
                    type(e).__name__,
                )

        # 2. Fallback STT — one shared deadline across models. A timeout or
        # connect error skips the rest so a dead box cannot burn 5s+5s.
        # LAN/device must not follow a cloud fallback URL.
        use_fallback = True
        try:
            from ..core.processing_scope import allows_url
            use_fallback = allows_url("stt", self._stt_fallback_url)
        except Exception:
            use_fallback = True
        if use_fallback and self._stt_fallback_url:
            fallback_budget = lp.remote_stt.fallback_timeout_s()
            deadline = lp.time.monotonic() + fallback_budget
            try:
                for model_name in lp.remote_stt.fallback_models():
                    remaining = deadline - lp.time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        resp = await self._http_client.post(
                            self._stt_fallback_url,
                            headers=headers,
                            files=files,
                            data={"model": model_name},
                            timeout=lp.remote_stt.fallback_httpx_timeout(remaining),
                        )
                        if resp.status_code == 200:
                            text = resp.json().get("text", "") or ""
                            if text:
                                self._last_stt_backend = "fallback"
                                return text
                    except asyncio.CancelledError:
                        raise
                    except (lp.httpx.TimeoutException, lp.httpx.ConnectError):
                        lp.logger.warning(
                            "Fallback STT %s failed (%s); skipping remaining models",
                            model_name,
                            "timeout/connect",
                        )
                        break
                    except Exception:
                        continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                lp.logger.error("Fallback STT failed (%s)", type(e).__name__)

        try:
            from ..core.processing_scope import current as scope_now
            if scope_now() == "lan":
                text = await self._transcribe_onboard(wav_bytes)
                if text:
                    self._last_stt_backend = "onboard"
                    return text
        except Exception:
            lp.logger.warning("LAN onboard STT fallback failed", exc_info=True)

        return ""
