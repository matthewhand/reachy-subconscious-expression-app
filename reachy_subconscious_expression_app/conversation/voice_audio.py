"""Worker-owned wake capture, playback and primary-to-GPT-Live failover."""
import asyncio
import os

from . import voice_mode
from .gpt_live_client import GPTLiveClient, configured_bridge


def permitted_bridge(*, pinned_haru=False):
    from ..core import processing_scope
    if os.getenv("REACHY_GPT_LIVE_ENABLED") != "1":
        return None
    scope = processing_scope.current()
    if scope == "cloud" or (
        scope == "lan" and pinned_haru
        and os.getenv("REACHY_GPT_LIVE_ALLOW_CLOUD_FROM_HARU") == "1"
    ):
        return configured_bridge()
    return None


class PrimaryFailure(Exception):
    """The selected primary failed during an authorized conversation."""


async def route_call(primary, fallback, allow_fallback, discard, *, primary_failed=None):
    try:
        await primary()
    except PrimaryFailure:
        if primary_failed is not None:
            primary_failed()
        if not allow_fallback():
            return
        discard()
        await fallback()


def _playback_allowed() -> bool:
    from ..behaviours import estop_latch, sleep_lock
    from ..core.live_contracts import read_live_guardian_state

    if estop_latch.is_latched() or sleep_lock.is_locked():
        return False
    state = read_live_guardian_state()
    return bool(
        state and state.get("online") is True and state.get("updated_at") is not None
        and not (state.get("motor_estop") or state.get("sleep_locked")
                 or state.get("guard_mode_engaged"))
        and str(state.get("state", "")).upper() in {"IDLE", "LISTENING", "THINKING", "SPEAKING"}
    )


class Speaker:
    def __init__(self, sd):
        self.sd = sd
        self.output = None
        self.last_played = 0.0

    def close(self):
        output, self.output = self.output, None
        if output is not None:
            try:
                output.abort()
            finally:
                output.close()

    async def play(self, rate, pcm, *, audible=True):
        if not pcm:
            return False
        if not _playback_allowed():
            self.close()
            return False
        if self.output is None or int(self.output.samplerate) != rate:
            self.close()
            self.output = self.sd.RawOutputStream(samplerate=rate, channels=1, dtype="int16",
                                        device=os.getenv("REACHY_VOICE_OUTPUT_DEVICE") or None)
            self.output.start()
        if audible:
            self.last_played = asyncio.get_running_loop().time() + len(pcm) / (rate * 2) + .15
        for offset in range(0, len(pcm), 4096):
            self.output.write(pcm[offset:offset + 4096])
            await asyncio.sleep(0)
            if not _playback_allowed():
                self.close()
                return False
        return True


def local_handler_type(session):
    from .local_pipeline import LocalPipelineHandler

    class AudioHandler(LocalPipelineHandler):
        voice_only = True

        def _prime_voice_session(self):
            self._voice_session = session

        def _think_cue_policy(self):
            return "skip"

        def _llm_request_payload(self, *args, **kwargs):
            payload = super()._llm_request_payload(*args, **kwargs)
            payload.pop("tools", None)
            payload.pop("tool_choice", None)
            return payload

        async def _maybe_sleep_intent(self, *args, **kwargs):
            return False

        async def _dispatch_registry_tool(self, name, arguments):
            return '{"ok":false,"error":"voice_only"}'

        async def _abandon_dead_haru(self, reason):
            self._voice_session = voice_mode.unavailable_haru_session(reason)

        async def _abandon_dead_pipecat(self, reason):
            self._voice_session = voice_mode.unavailable_pipecat_session(reason)

    return AudioHandler


class HaruPrimary:
    """One speech.cpp session, using the existing Reachy Haru card and TLS settings."""

    def __init__(self, session, muted):
        self._voice_session = session
        self.muted = muted

    async def start_up(self):
        from . import haru_client
        try:
            async with asyncio.timeout(12):
                if not await haru_client.start_for_conversation():
                    raise PrimaryFailure()
        except TimeoutError as exc:
            raise PrimaryFailure() from exc

    async def emit(self):
        import numpy as np
        from . import haru_client
        client = haru_client.get_client()
        # Drain the last frame when a provider sends audio followed by end.
        item = await client.take_remote_pcm()
        if item:
            rate, pcm = item
            return rate, np.frombuffer(pcm, dtype="<i2")
        if client.ended:
            raise PrimaryEnded()
        if client.last_error or not client.ready:
            raise PrimaryFailure()

    async def receive(self, frame):
        from . import haru_client
        haru_client.feed(frame[1].tobytes(), mute=self.muted())

    async def shutdown(self):
        from . import haru_client
        await haru_client.stop_for_conversation()


class PrimaryEnded(Exception):
    """The primary sent an ordinary end of conversation."""


class AudioPorts:
    def __init__(self, *, haru_primary=False):
        self.haru_primary = haru_primary

    async def announce(self, path):
        from pathlib import Path
        import sounddevice as sd
        import numpy as np
        from ..tts.audio_sink import _load_wav_float32, _maybe_normalized_wav, _mark_own_speech
        clip = Path(path)
        if not clip.is_absolute() or clip.suffix.lower() != ".wav" or not clip.is_file() or clip.stat().st_size > 16000000:
            return False
        samples, rate = await asyncio.to_thread(_load_wav_float32, _maybe_normalized_wav(clip))
        if not 8000 <= rate <= 96000 or len(samples) > 60 * rate:
            return False
        speaker = Speaker(sd)
        try:
            _mark_own_speech(clip, len(samples) / rate)
            size = max(1, rate // 25)
            for offset in range(0, len(samples), size):
                pcm = np.clip(samples[offset:offset+size] * 32767, -32768, 32767).astype("<i2")
                if not await speaker.play(rate, pcm.tobytes()):
                    return False
            if speaker.output is not None:
                speaker.output.stop()
            return True
        finally:
            speaker.close()

    def listener(self, models, detected, *, on_stop):
        from ..wakewords.listener import WakeWordListener
        loop = asyncio.get_running_loop()
        return WakeWordListener(
            models, lambda name, score: loop.call_soon_threadsafe(detected, name, score),
            on_stop=lambda name, score: loop.call_soon_threadsafe(on_stop, name, score),
        )

    async def converse(self, queue, wake_id=None):
        def load_backends():
            import numpy
            import sounddevice
            import webrtcvad
            return numpy, sounddevice, webrtcvad

        worker_status = None

        def report(status, path="haru"):
            nonlocal worker_status
            if self.haru_primary:
                worker_status = status
                voice_mode.record_voice_path(path, worker_status=status)

        if self.haru_primary:
            from ..core.processing_scope import classify_url
            if not voice_mode.haru_enabled() or classify_url(voice_mode.haru_url()) == "cloud":
                report("haru_blocked", "haru_unavailable")
                return
            session = voice_mode.VoiceSession("haru", "haru", None, False)
            report("haru_connecting")
        else:
            session = voice_mode.resolve_session(wake_id=wake_id)
            if session.fail_closed or session.path not in {"local", "haru", "diarize", "pipecat"}:
                return
        try:
            np, sd, webrtcvad = await asyncio.to_thread(load_backends)
            vad = webrtcvad.Vad(2)
        except Exception:
            report("worker_error", "haru_unavailable")
            raise
        now = asyncio.get_running_loop().time
        speaker = Speaker(sd)
        play = speaker.play

        def discard():
            speaker.close()
            while not queue.empty():
                queue.get_nowait()

        async def run_primary():
            if self.haru_primary:
                from ..conscious.conv_activity import mark_conversation_activity
                echo_gate = os.getenv("REACHY_HARU_ECHO_GATE", "1").strip().lower() not in {"0", "false", "off", "no"}
                handler = HaruPrimary(session, lambda: echo_gate and now() <= speaker.last_played)
            else:
                handler_type = await asyncio.to_thread(local_handler_type, session)
                handler = handler_type(deps=None)
            loop = asyncio.get_running_loop()
            expired = loop.create_future()
            deadline = None
            timer = None
            monitor_reply = fallback_allowed()

            def check_deadline():
                if expired.done() or (deadline is not None and now() >= deadline):
                    raise PrimaryFailure()

            def arm_deadline():
                nonlocal deadline, timer
                if timer is not None:
                    timer.cancel()
                deadline = now() + 12
                timer = loop.call_at(deadline, expired.set_result, None)

            async def render():
                nonlocal deadline, timer
                while True:
                    try:
                        item = await handler.emit()
                    except PrimaryEnded:
                        return
                    check_deadline()
                    if isinstance(item, tuple) and len(item) == 2:
                        rate, samples = item
                        audio = np.asarray(samples, dtype="<i2")
                        audible = bool(audio.size and np.any(np.abs(audio.astype(np.int32)) > 100))
                        if audible and timer is not None:
                            timer.cancel()
                            timer = None
                            deadline = None
                        played = await play(int(rate), audio.tobytes(), audible=audible)
                        if self.haru_primary and audible and played:
                            mark_conversation_activity()

            async def feed():
                pending = bytearray()
                while True:
                    if handler._voice_session.fail_closed:
                        raise PrimaryFailure()
                    try:
                        block = await asyncio.wait_for(queue.get(), .12)
                    except TimeoutError:
                        continue
                    check_deadline()
                    if monitor_reply or self.haru_primary:
                        pending.extend(block)
                        while len(pending) >= 640:
                            frame = bytes(pending[:640])
                            del pending[:640]
                            if now() > speaker.last_played and any(frame) and vad.is_speech(frame, 16000):
                                if self.haru_primary:
                                    mark_conversation_activity()
                                if monitor_reply:
                                    arm_deadline()
                    await handler.receive((16000, np.frombuffer(block, dtype="<i2")))

            try:
                await handler.start_up()
                if handler._voice_session.fail_closed:
                    raise PrimaryFailure()
                report("haru_connected")
                tasks = [asyncio.create_task(render()), asyncio.create_task(feed())]
                try:
                    done, _ = await asyncio.wait([*tasks, expired], return_when=asyncio.FIRST_COMPLETED)
                    check_deadline()
                    for task in done:
                        task.result()
                finally:
                    if timer is not None:
                        timer.cancel()
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
            finally:
                await handler.shutdown()

        def fallback_route():
            allowed_modes = os.getenv("REACHY_GPT_LIVE_FALLBACK_FROM", "").split(",")
            if session.mode not in allowed_modes:
                return None
            return permitted_bridge(pinned_haru=self.haru_primary and session.path == "haru")

        def fallback_allowed():
            return bool(fallback_route())

        async def run_fallback():
            route = fallback_route()
            if route:
                report("fallback_connecting", "haru_unavailable")
                client = GPTLiveClient(*route, detect_speech=vad.is_speech,
                                       tunnel_socket=os.getenv("REACHY_GPT_LIVE_TUNNEL_SOCKET"))
                connected = await stream_fallback(
                    client, queue, play, lambda: now() <= speaker.last_played,
                    started=lambda: report("fallback_connected", "gpt_live"),
                )
                if not connected:
                    report("fallback_failed", "haru_unavailable")

        try:
            await route_call(
                run_primary, run_fallback, fallback_allowed, discard,
                primary_failed=lambda: report("haru_failed", "haru_unavailable"),
            )
        except Exception:
            report("worker_error", "haru_unavailable")
            raise
        finally:
            try:
                speaker.close()
            finally:
                if worker_status in ("haru_connecting", "haru_connected"):
                    report("haru_idle")
                elif worker_status == "fallback_connecting":
                    report("haru_failed", "haru_unavailable")
                elif worker_status == "fallback_connected":
                    report("fallback_ended", "haru_unavailable")



async def stream_fallback(client, queue, play, muted, *, started=None) -> bool:
    try:
        if not await client.start():
            return False
        if started is not None:
            started()

        async def pump():
            pending = bytearray()
            while client.ready:
                pending.extend(await queue.get())
                while len(pending) >= 640:
                    client.feed(bytes(pending[:640]), mute=muted())
                    del pending[:640]
        sender = asyncio.create_task(pump())
        try:
            while client.ready or client.pending_playback:
                if sender.done():
                    sender.result()
                item = await client.take_remote_pcm()
                if item:
                    await play(*item)
        finally:
            sender.cancel()
            await asyncio.gather(sender, return_exceptions=True)
        return True
    finally:
        await client.stop()
