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
        mock_token = "fixture_only_" * 3
        speech = np.full(320, 1234, dtype="<i2").tobytes()

        def mark(name):
            events.append((name, round(loop.time() - start, 4)))

        async def dialogue(request):
            mark("haru_open")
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
            if case == "slow":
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

            def write(self,pcm):
                output.extend(np.unique(np.frombuffer(pcm,dtype="<i2")).tolist())
                mark("sink")

            def abort(self):
                pass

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
                "webrtcvad":SimpleNamespace(Vad=lambda _:SimpleNamespace(is_speech=lambda b, rate:any(b))),
                "reachy_subconscious_expression_app.conversation.local_pipeline":None,
                "reachy_subconscious_expression_app.conversation.pipecat_client":None,
            }))
            stack.enter_context(patch.object(estop_latch,"is_latched",return_value=False))
            stack.enter_context(patch.object(sleep_lock,"is_locked",return_value=False))
            stack.enter_context(patch.object(live_contracts,"read_guardian_state",side_effect=lambda _path=None: {
                    "state": "IDLE", "online": True, "updated_at": time.time(),
                }))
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
            async with asyncio.timeout(16 if case=="slow" else 4):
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
