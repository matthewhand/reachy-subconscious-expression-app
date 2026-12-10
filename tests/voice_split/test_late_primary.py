"""Exercise the actual 12-second boundary even if primary input is blocked."""
import time
import asyncio
from contextlib import ExitStack
import json
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
import numpy as np

from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
from reachy_subconscious_expression_app.conversation import voice_audio
from reachy_subconscious_expression_app.core import live_contracts


class LatePrimary(unittest.IsolatedAsyncioTestCase):
    async def test_slow_primary_closed_before_audible_fallback(self):
        loop = asyncio.get_running_loop()
        events = {}
        primary_active = False
        sockets = 0
        owners = 0
        peak = 0
        played = []
        delayed = []
        silent_output = asyncio.Event()
        queue = asyncio.Queue()
        emitter = asyncio.Queue()
        slow_pcm = np.full(320, 2323, dtype="<i2")
        fallback_pcm = np.full(320, 4343, dtype="<i2")
        session = SimpleNamespace(path="pipecat", mode="pipecat_fast", fail_closed=False)

        async def transmit_late_reply():
            await asyncio.sleep(12.05)
            events["late_generated"] = loop.time()
            emitter.put_nowait((16000, slow_pcm))

        class Primary:
            def __init__(self, deps):
                self._voice_session = session

            async def start_up(self):
                nonlocal primary_active
                primary_active = True
                emitter.put_nowait((16000, np.zeros(320, dtype="<i2")))

            async def receive(self, frame):
                if np.any(frame[1]):
                    events["speech"] = loop.time()
                    delayed.append(asyncio.create_task(transmit_late_reply()))
                    queue.put_nowait(bytes(640))
                else:
                    # Independent provider output may arrive while its input stalls.
                    await asyncio.sleep(13)

            async def emit(self):
                return await emitter.get()

            async def shutdown(self):
                nonlocal primary_active
                primary_active = False
                events["primary_closed"] = loop.time()

        class Sink:
            write_available = 2048

            def __init__(self, samplerate, **kwargs):
                self.samplerate = samplerate

            def start(self):
                nonlocal owners, peak
                owners += 1
                peak = max(peak, owners)

            def write(self, pcm):
                sample = int(np.frombuffer(pcm, dtype="<i2")[0])
                played.append(sample)
                if sample == 0:
                    silent_output.set()

            def abort(self):
                pass

            def close(self):
                nonlocal owners
                owners -= 1

        async def mock_bridge(request):
            nonlocal sockets
            self.assertFalse(primary_active)
            self.assertEqual(owners, 0)
            self.assertEqual(request.headers["Authorization"], "Bearer " + "t" * 32)
            sockets += 1
            events["fallback_connected"] = loop.time()
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            self.assertEqual((await ws.receive_json())["type"], "start")
            await ws.send_json(dict(type="started", backend="gpt-live-1.1",
                                    speech_detector="caller_vad_v1", sample_rate=24000,
                                    frame_samples=3200))
            await ws.send_bytes(fallback_pcm.tobytes())
            await asyncio.sleep(.2)  # Keep both late output and fallback playback observable.
            await ws.send_json(dict(type="end", reason="end_call", finalization_confirmed=True))
            await ws.close()
            events["bridge_closed"] = loop.time()
            return ws

        app = web.Application()
        path = "/v1/reachy/gpt-live"
        app.router.add_get(path, mock_bridge)
        async with TestServer(app, host="127.0.0.1") as server:
            with ExitStack() as stack:
                stack.enter_context(patch.dict(sys.modules, {
                    "reachy_subconscious_expression_app.conversation.local_pipeline":
                        SimpleNamespace(LocalPipelineHandler=Primary),
                    "sounddevice": SimpleNamespace(RawOutputStream=Sink),
                    "webrtcvad": SimpleNamespace(Vad=lambda _: SimpleNamespace(is_speech=lambda b, r: any(b))),
                }))
                stack.enter_context(patch.dict(os.environ, {"REACHY_GPT_LIVE_FALLBACK_FROM":"pipecat_fast",
                                                          "REACHY_GPT_LIVE_TUNNEL_SOCKET":""}))
                stack.enter_context(patch.object(voice_audio.voice_mode, "resolve_session", return_value=session))
                stack.enter_context(patch.object(voice_audio, "permitted_bridge",
                    return_value=(str(server.make_url(path)).replace("http:", "ws:"), "t" * 32)))
                stack.enter_context(patch.object(estop_latch, "is_latched", return_value=False))
                stack.enter_context(patch.object(sleep_lock, "is_locked", return_value=False))
                stack.enter_context(patch.object(live_contracts, "read_guardian_state", side_effect=lambda _path=None: {
                    "state": "IDLE", "online": True, "updated_at": time.time(),
                }))
                task = asyncio.create_task(voice_audio.AudioPorts().converse(queue, "okay_nabu"))
                try:
                    await asyncio.wait_for(silent_output.wait(), 2)
                    queue.put_nowait(np.full(320, 919, dtype="<i2").tobytes())
                    await asyncio.wait({task}, timeout=14)
                    if task.done():
                        task.result()
                finally:
                    task.cancel()
                    await asyncio.gather(task, *delayed, return_exceptions=True)
        print("late_primary", json.dumps(dict(
            timing={k:round(v-events["speech"], 4) for k,v in events.items()},
            samples=played, sockets=sockets, peak_owners=peak, remaining_owners=owners)), flush=True)
        self.assertEqual(played, [0, 4343])
        self.assertEqual((sockets, peak, owners), (1, 1, 0))
        self.assertLessEqual(events["primary_closed"], events["fallback_connected"])
        self.assertLess(events["fallback_connected"] - events["speech"], 12.5)
        self.assertGreaterEqual(events["primary_closed"] - events["speech"], 11.99)
        self.assertLess(events["fallback_connected"], events["bridge_closed"])
