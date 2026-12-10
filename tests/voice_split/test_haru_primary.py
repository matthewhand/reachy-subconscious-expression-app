"""Wire-level tests for the production worker with loopback-only speech.cpp and GPT-Live peers."""
import time
import asyncio
from contextlib import AsyncExitStack
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
import numpy as np

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.conversation import haru_client
from reachy_subconscious_expression_app.conversation.voice_worker import Worker, production_ports
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.conscious import conv_activity


class HaruWorker(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, case, scope="cloud", *, consent=False,
                       expect_fallback=None, settings_override=None, unpinned=False):
        loop = asyncio.get_running_loop()
        start = loop.time()
        events = []
        output = []
        owners = 0
        peak = 0
        statuses = []
        write_voice_path = live_contracts.write_voice_path

        def observe_path(*args, **kwargs):
            if "worker_status" in kwargs:
                statuses.append(kwargs["worker_status"])
            return write_voice_path(*args, **kwargs)

        queued = asyncio.Event()
        first_write = asyncio.Event()
        peer_closed = asyncio.Event()
        mock_token = "fixture_only_" * 3
        speech = np.full(320, 1234, dtype="<i2").tobytes()
        fresh_speech = np.full(320, 2345, dtype="<i2").tobytes()
        sink_ready = asyncio.Event()

        guard_case = case in {
            "impulse", "loud_impulse", "positive", "gated", "backpressure", "late_full", "fresh_while_blocked",
        }
        tone = np.rint(2400 * np.sin(2 * np.pi * 440 * np.arange(3200) / 24000)).astype("<i2")
        impulse = np.zeros(3200, dtype="<i2")
        impulse[0] = 32767 if case == "loud_impulse" else 101
        rejected_writes = []
        first_frames = {}

        def sustained(pcm):
            # Two consecutive 20 ms windows over the Haru threshold in this fixture.
            samples = np.frombuffer(pcm, dtype="<i2")
            windows = len(samples) // 480
            if windows < 2:
                return False
            levels = np.sqrt(np.mean(samples[:windows * 480].reshape(windows, 480).astype(float) ** 2, axis=1))
            return bool(np.any((levels[1:] > haru_client.AUDIBLE_RMS) & (levels[:-1] > haru_client.AUDIBLE_RMS)))

        def mark(name):
            events.append((name, round(loop.time() - start, 4)))

        def first(name):
            first_frames.setdefault(name, round(loop.time() - start, 6))

        def detect(pcm, rate):
            spoken = any(pcm)
            if spoken:
                first_frames["end_of_input"] = round(loop.time() - start, 6)
            if case == "fresh_while_blocked" and pcm == fresh_speech:
                mark("fresh_turn")
                sink_ready.set()
            return spoken

        original_start = haru_client.HaruClient.start
        original_audio = haru_client.HaruClient._on_audio

        async def start_measured(client, *args, **kwargs):
            first("connect_start")
            ready = await original_start(client, *args, **kwargs)
            if ready:
                first("ready")
            return ready

        def audio_measured(client, pcm):
            if sustained(pcm):
                first("sustained_pcm")
            original_audio(client, pcm)

        async def dialogue(request):
            mark("haru_open")
            if case in {"bad_gateway", "fallback_stop"}:
                mark("haru_bad_gateway")
                raise web.HTTPBadGateway()
            if case == "busy":
                mark("haru_refused")
                raise web.HTTPConflict()
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json(timeout=2)
            self.assertEqual((hello["type"], hello["sample_rate"], hello["name"]),
                             ("start", 24000, "Fixture"))
            await ws.send_json({"type":"started","sample_rate":24000,"frame_samples":3200})
            if case == "drop":
                await ws.close()
                mark("haru_drop")
                return ws
            pcm = await ws.receive_bytes(timeout=2)
            self.assertEqual(len(pcm),6400)
            self.assertTrue(any(pcm))
            mark("haru_input")
            if case == "active_stop":
                await ws.send_bytes(tone.tobytes())
                try:
                    async for event in ws:
                        if event.type is web.WSMsgType.TEXT and event.json()["type"] == "hang_up":
                            mark("haru_hangup")
                            # Keep the socket open without sending a Haru end acknowledgement.
                finally:
                    mark("haru_closed")
                    peer_closed.set()
                return ws
            elif guard_case:
                if case == "late_full":
                    await asyncio.sleep(11.8)
                payload = impulse if case in {"impulse", "loud_impulse"} else tone
                await ws.send_bytes(payload.tobytes())
                await ws.send_bytes(bytes(6400))
                try:
                    goodbye = await ws.receive_json(timeout=12.40)
                    self.assertEqual(goodbye["type"], "hang_up")
                    mark("primary_hung_up")
                    if case in {"impulse", "loud_impulse"}:
                        await ws.send_bytes(tone.tobytes())
                        mark("late_tone_sent")
                except TimeoutError:
                    mark("provider_ended_first")
                await ws.send_json({"type": "end"})
            elif case == "slow":
                # Keep the provider independent of the worker deadline.
                queued.set()
                message = await ws.receive_json(timeout=14)
                self.assertEqual(message["type"], "hang_up")
                await ws.send_bytes(speech)
                mark("late_haru_reply")
                await ws.send_json({"type":"end"})
            else:
                await ws.send_bytes(speech)
                await ws.send_json({"type":"end"})
            await ws.close()
            mark("haru_closed")
            return ws

        async def fallback(request):
            self.assertEqual(request.headers["Authorization"], "Bearer " + mock_token)
            mark("gpt_open")
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            hello = await ws.receive_json(timeout=2)
            self.assertEqual(hello["speech_detector"], "caller_vad_v1")
            await ws.send_json(dict(type="started", backend="gpt-live-1.1",
                                    speech_detector="caller_vad_v1", sample_rate=24000,
                                    frame_samples=3200))
            if case == "fallback_stop":
                async def send_audio():
                    while True:
                        await ws.send_bytes(tone.tobytes())
                        await asyncio.sleep(.01)

                audio = asyncio.create_task(send_audio())
                try:
                    async for event in ws:
                        if event.type is web.WSMsgType.TEXT and event.json()["type"] == "hang_up":
                            mark("bridge_hangup")
                            # Keep sending output without answering hang_up.
                finally:
                    audio.cancel()
                    await asyncio.gather(audio, return_exceptions=True)
                    mark("gpt_closed")
                    peer_closed.set()
                return ws
            await ws.send_bytes(np.full(320,4343,dtype="<i2").tobytes())
            await ws.send_json(dict(type="end", reason="end_call", finalization_confirmed=True))
            await ws.close()
            mark("gpt_closed")
            return ws

        class Sink:
            def __init__(self,samplerate,**kwargs):
                self.samplerate = samplerate

            def start(self):
                nonlocal owners, peak
                owners += 1
                peak = max(peak,owners)

            @property
            def write_available(self):
                if case == "fresh_while_blocked" and not sink_ready.is_set():
                    if not queued.is_set():
                        mark("sink_blocked")
                        queued.set()
                        worker.audio.put_nowait(fresh_speech)
                    return 0
                return 0 if case in {"backpressure", "late_full"} else 4096

            def write(self,pcm):
                if case in {"backpressure", "late_full"}:
                    rejected_writes.append(True)
                    raise OSError("fixture has no writable frames")
                first("sink_write")
                if sustained(pcm):
                    first("sustained_sink_write")
                output.extend(np.unique(np.frombuffer(pcm,dtype="<i2")).tolist())
                mark("sink")
                first_write.set()

            def abort(self):
                mark("sink_abort")

            def close(self):
                nonlocal owners
                owners -= 1

        async with AsyncExitStack() as stack:
            async def endpoint(path, handler):
                app = web.Application()
                app.router.add_get(path,handler)
                host = await stack.enter_async_context(TestServer(app,host="127.0.0.1"))
                return str(host.make_url(path)).replace("http:","ws:")

            haru = await endpoint("/v1/dialogue", dialogue)
            bridge = await endpoint("/v1/reachy/gpt-live", fallback)
            root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
            settings = root/"settings.json"
            settings.write_text(json.dumps({"voice_mode":"pipecat_fast","processing_scope":scope}))
            card = root/"haru.json"
            card.write_text(json.dumps({"name":"Fixture","persona":"Synthetic test."}))
            options = {"REACHY_WAKEWORD_VOICE_MODES":"okay_nabu:pipecat_fast",
                       "REACHY_USER_SETTINGS_FILE":str(settings),"REACHY_HARU_ENABLED":"1",
                       "REACHY_VOICE_PATH_FILE":str(root/"voice"),"REACHY_HARU_SETTINGS_FILE":str(card),
                       "REACHY_HARU_URL":haru,"REACHY_GPT_LIVE_ENABLED":"1",
                       "REACHY_GPT_LIVE_BRIDGE_URL":bridge,"REACHY_GPT_LIVE_BRIDGE_TOKEN":mock_token,
                       "REACHY_GPT_LIVE_FALLBACK_FROM":"haru","REACHY_GPT_LIVE_TUNNEL_SOCKET":"",
                       "NO_PROXY":"127.0.0.1","no_proxy":"127.0.0.1"}
            options["REACHY_GPT_LIVE_ALLOW_CLOUD_FROM_HARU"] = "1" if consent else "0"
            if unpinned:
                options["REACHY_WAKEWORD_VOICE_MODES"] = "okay_nabu:haru"
            options.update(settings_override or {})
            stack.enter_context(patch.dict(os.environ,options))
            stack.enter_context(patch.dict(sys.modules,{
                "sounddevice":SimpleNamespace(RawOutputStream=Sink),
                "webrtcvad":SimpleNamespace(Vad=lambda _:SimpleNamespace(is_speech=detect)),
                "reachy_subconscious_expression_app.conversation.local_pipeline":None,
                "reachy_subconscious_expression_app.conversation.pipecat_client":None,
            }))
            stack.enter_context(patch.object(estop_latch,"is_latched",return_value=False))
            stack.enter_context(patch.object(sleep_lock,"is_locked",return_value=False))
            stack.enter_context(patch.object(live_contracts,"read_guardian_state",side_effect=lambda _path=None: {
                    "state": "SLEEPING" if case == "gated" else "IDLE", "online": True, "updated_at": time.time(),
                }))
            stack.enter_context(patch.object(haru_client.HaruClient, "start", start_measured))
            stack.enter_context(patch.object(haru_client.HaruClient, "_on_audio", audio_measured))
            stack.enter_context(patch.object(conv_activity,"CONV_ACTIVITY_FILE",root/"activity"))
            stack.enter_context(patch.object(haru_client,"_client",None))
            stack.enter_context(patch.object(live_contracts, "write_voice_path", observe_path))
            ports = production_ports()
            if unpinned:
                from reachy_subconscious_expression_app.conversation import voice_audio
                # The legacy selector resolves Haru from a wake map. Give its
                # test handler the same loopback transport as the pinned path.
                def handler_type(session):
                    return lambda deps: voice_audio.HaruPrimary(session, lambda: False)
                stack.enter_context(patch.object(voice_audio, "local_handler_type", handler_type))
                ports = voice_audio.AudioPorts()
            worker = Worker(ports, root/"restart")
            # Supervisor has already admitted the call. Only synthetic 20 ms blocks enter.
            for _ in range(7):
                worker.audio.put_nowait(speech)
            if case in {"active_stop", "fallback_stop"}:
                worker.listener = SimpleNamespace(
                    set_stop_only=lambda _enabled: None,
                    is_armed=lambda: False,
                    models_wanted=lambda: False,
                    models_resident=lambda: False,
                )
                worker.models = ("okay_nabu",)
                state = dict(call="synthetic", wake_id="okay_nabu", models=["okay_nabu"],
                             armed=False, tap=False, wanted=False, sleep_at=None, clip=None)
                async with asyncio.timeout(6):
                    await worker.update(state)
                    await first_write.wait()
                    await asyncio.sleep(0)
                    mark("stop_detected")
                    worker.set_stop_word("stop", .94)
                    await asyncio.sleep(0)
                    ack = await worker.update(state)
                    mark("stop_ack")
                    if case == "fallback_stop":
                        times = dict(events)
                        print("fallback_stop", json.dumps(events), flush=True)
                        self.assertLess(times["stop_ack"] - times["stop_detected"], 1)
                    await peer_closed.wait()
                self.assertEqual(ack["ended"], "synthetic")
                self.assertTrue(worker.audio.empty())
            else:
                async with asyncio.timeout(16 if case == "slow" or guard_case else 4):
                    await worker.run_call("synthetic", "okay_nabu")
            self.assertEqual(worker.ended, "synthetic")
            if scope != "cloud":
                from reachy_subconscious_expression_app.core import processing_scope
                self.assertEqual(processing_scope.current(), scope)
                self.assertFalse(processing_scope.allows("other_stage", "cloud"))
            worker_snapshot = live_contracts.read_voice_path()
            mark("worker_ended")
            if case == "healthy":
                self.assertTrue((root/"activity").exists())

        names = [name for name,_ in events]
        if case in {"active_stop", "fallback_stop"}:
            times = dict(events)
            print("haru_stop", json.dumps(dict(events=events, peak_sinks=peak,
                                              remaining_sinks=owners)), flush=True)
            self.assertLess(names.index("sink"), names.index("stop_detected"))
            self.assertEqual(names.count("haru_open"), 1)
            if case == "fallback_stop":
                self.assertEqual((names.count("gpt_open"), names.count("gpt_closed")), (1, 1))
            else:
                self.assertIn("haru_closed", names)
                self.assertNotIn("gpt_open", names)
            self.assertLess(times["sink_abort"] - times["stop_detected"], .5)
            self.assertLess(times["stop_ack"] - times["stop_detected"], 1)
            self.assertEqual((peak, owners), (1, 0))
            return
        if guard_case:
            times = dict(events)
            print("haru_guard", json.dumps(dict(case=case, frames=first_frames, events=events,
                  impulse_rms=haru_client.pcm_rms(impulse.tobytes()), fallback_count=names.count("gpt_open"),
                  peak_sinks=peak, remaining_sinks=owners, attempted_full_sink=len(rejected_writes))), flush=True)
            self.assertEqual(names.count("haru_open"), 1)
            expect_failover = case in {"impulse", "loud_impulse", "fresh_while_blocked"}
            self.assertEqual((names.count("gpt_open"), names.count("gpt_closed")), (int(expect_failover),) * 2)
            self.assertEqual(owners, 0)
            self.assertLessEqual(peak, 1)
            self.assertFalse(rejected_writes)
            self.assertLess(first_frames["ready"], first_frames["end_of_input"])
            if case in {"impulse", "loud_impulse"}:
                self.assertLess(names.index("late_tone_sent"), names.index("gpt_open"))
                self.assertEqual(set(output), {0, int(impulse[0]), 4343})
                self.assertNotIn("sustained_sink_write", first_frames)
                self.assertTrue(11.9 < times["primary_hung_up"] - first_frames["end_of_input"] < 12.4)
            elif case == "fresh_while_blocked":
                self.assertLess(names.index("sink_blocked"), names.index("fresh_turn"))
                self.assertLess(times["fresh_turn"], first_frames["sustained_sink_write"])
                self.assertLess(names.index("primary_hung_up"), names.index("gpt_open"))
                self.assertTrue(11.9 < times["gpt_open"] - times["fresh_turn"] < 12.5)
                self.assertEqual(set(output), set(tone.tolist()) | {0, 4343})
                self.assertEqual((peak, owners), (1, 0))
            elif case == "positive":
                self.assertIn("provider_ended_first", names)
                self.assertLess(first_frames["end_of_input"], first_frames["sustained_pcm"])
                self.assertLessEqual(first_frames["sustained_pcm"], first_frames["sustained_sink_write"])
                self.assertGreater(times["worker_ended"] - first_frames["end_of_input"], 12)
                self.assertEqual(set(output), set(tone.tolist()) | {0})
            else:
                self.assertIn("sustained_pcm", first_frames)
                self.assertNotIn("sink_write", first_frames)
                elapsed = times["primary_hung_up"] - first_frames["end_of_input"]
                if case == "late_full":
                    self.assertTrue(11.9 < elapsed < 12.4)
                else:
                    self.assertTrue(0 < elapsed < 3)
            return
        cloud = case != "healthy" and scope == "cloud"
        if expect_fallback is not None:
            cloud = expect_fallback
        self.assertEqual(names.count("haru_open"),1)
        self.assertEqual(names.count("gpt_open"),int(cloud))
        self.assertEqual(names.count("gpt_closed"),int(cloud))
        self.assertEqual(set(output), {4343} if cloud else {1234} if case=="healthy" else set())
        self.assertEqual((peak, owners), (int(bool(output)), 0))
        if unpinned:
            self.assertEqual(statuses, [])
        else:
            self.assertEqual(statuses[0], "haru_connecting")
            self.assertEqual(worker_snapshot["worker_status"], statuses[-1])
            if case == "healthy":
                self.assertEqual(statuses, ["haru_connecting", "haru_connected", "haru_idle"])
            elif cloud:
                self.assertEqual(statuses[-4:], [
                    "haru_failed", "fallback_connecting", "fallback_connected", "fallback_ended",
                ])
            else:
                self.assertEqual(statuses[-1], "haru_failed")

        if case == "slow":
            self.assertTrue(queued.is_set())
            self.assertLess(names.index("late_haru_reply"),names.index("gpt_open"))
            times = dict(events)
            self.assertTrue(11.9 < times["late_haru_reply"]-times["haru_input"] < 12.5,events)
        print("haru_route",json.dumps(dict(case=case,scope=scope,consent=consent,events=events,samples=output,
                                            peak_sinks=peak,remaining_sinks=owners)),flush=True)

    async def test_healthy_haru_clean_end(self):
        await self.exercise("healthy")

    async def test_haru_bad_gateway_uses_one_private_fallback_when_allowed(self):
        await self.exercise("bad_gateway", "lan", consent=True, expect_fallback=True)

    async def test_haru_bad_gateway_closes_locally_without_fallback_consent(self):
        await self.exercise("bad_gateway", "lan", expect_fallback=False)

    async def test_haru_refused(self):
        await self.exercise("busy")

    async def test_haru_transport_drop(self):
        await self.exercise("drop")

    async def test_haru_refused_lan_scope(self):
        await self.exercise("busy","lan")

    async def test_lan_consent_after_haru_failure(self):
        await self.exercise("busy", "lan", consent=True, expect_fallback=True)

    async def test_lan_consent_healthy_haru(self):
        await self.exercise("healthy", "lan", consent=True, expect_fallback=False)

    async def test_device_scope_with_consent(self):
        # Fixture Haru runs on loopback, so device scope admits the primary.
        await self.exercise("busy", "device", consent=True, expect_fallback=False)

    async def test_lan_consent_still_checks_enable_mode_and_private_bridge(self):
        for settings in (
            {"REACHY_GPT_LIVE_ENABLED": "0"},
            {"REACHY_GPT_LIVE_FALLBACK_FROM": "pipecat_fast"},
            {"REACHY_GPT_LIVE_BRIDGE_TOKEN": "short"},
            {"REACHY_GPT_LIVE_BRIDGE_URL": "ws://example.invalid/v1/reachy/gpt-live"},
        ):
            with self.subTest(settings=settings):
                await self.exercise("busy", "lan", consent=True, expect_fallback=False,
                                    settings_override=settings)

    async def test_lan_consent_does_not_apply_to_unpinned_primary(self):
        await self.exercise("busy", "lan", consent=True, expect_fallback=False, unpinned=True)

    async def test_haru_late_during_handoff(self):
        await self.exercise("slow")

    async def test_impulse_and_silence_preserve_deadline_and_late_audio_is_discarded(self):
        await self.exercise("impulse", "lan", consent=True)

    async def test_sustained_rendered_reply_clears_deadline(self):
        await self.exercise("positive", "lan", consent=True)

    async def test_local_playback_guard_closes_without_cloud(self):
        await self.exercise("gated", "lan", consent=True)

    async def test_full_sink_closes_without_writing_or_calling_cloud(self):
        await self.exercise("backpressure", "lan", consent=True)

    async def test_loud_single_click_does_not_clear_response_timeout(self):
        await self.exercise("loud_impulse", "lan", consent=True)

    async def test_blocked_local_sink_at_deadline_does_not_open_cloud(self):
        await self.exercise("late_full", "lan", consent=True)

    async def test_queued_old_reply_cannot_clear_fresh_turn_deadline(self):
        await self.exercise("fresh_while_blocked", "lan", consent=True)

    async def test_active_stop_aborts_playback_when_haru_does_not_ack(self):
        await self.exercise("active_stop", "lan", consent=True)

    async def test_fallback_stop_aborts_playback_when_bridge_keeps_streaming(self):
        await self.exercise("fallback_stop", "lan", consent=True)
