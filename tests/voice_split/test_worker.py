"""Subprocess fixture; all audio, detections and provider responses are synthetic."""
import asyncio
import contextlib
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import unittest

from aiohttp import web
from reachy_subconscious_expression_app.conversation.gpt_live_client import GPTLiveClient
from reachy_subconscious_expression_app.conversation.voice_audio import PrimaryFailure, route_call, stream_fallback
from reachy_subconscious_expression_app.conversation.voice_worker import Worker, run
from reachy_subconscious_expression_app.guardian.voice_process import VoiceProcess

TOKEN = "x" * 32
URL = "ws://127.0.0.1:18127/v1/reachy/gpt-live"


class Input:
    def __init__(self, ports, models, callback):
        self.ports, self.models, self.callback = ports, models, callback
        self.armed = self.wanted = True
        self.stop_only = False

    def start(self):
        self.ports.note("mic_open")
        self.task = asyncio.create_task(self.ticks())

    async def ticks(self):
        while True:
            self.frame_tap(bytes(640))
            wake = self.ports.root / "wake"
            if self.armed and wake.exists():
                wake.unlink()
                self.callback(self.models[0], .96)
            if (self.armed or self.stop_only) and (self.ports.root / "stop-word").exists():
                (self.ports.root / "stop-word").unlink()
                self.on_stop("stop", .94)
            await asyncio.sleep(.02)

    def stop(self):
        self.task.cancel()
        self.ports.note("mic_close")

    def pause(self): self.armed = False
    def resume(self): self.armed = True
    def set_stop_only(self, enabled): self.stop_only = enabled
    def is_armed(self): return self.armed
    def models_wanted(self): return self.wanted
    def models_resident(self): return self.wanted
    def load_models(self): self.wanted = True
    def unload_models(self): self.wanted = False


class Ports:
    def __init__(self, root):
        self.root = Path(root)

    def note(self, event):
        with (self.root / "events").open("a") as f:
            print(os.getpid(), event, file=f)

    def listener(self, models, callback, *, on_stop):
        listener = Input(self, models, callback)
        listener.on_stop = on_stop
        return listener

    async def announce(self, path):
        self.note("clip_started")
        try:
            if path.endswith("hold.wav"):
                await asyncio.Event().wait()
            return True
        finally:
            self.note("clip_released")

    async def converse(self, queue, wake_id):
        config = json.loads((self.root / "config").read_text())
        self.note("primary:" + str(wake_id))
        async def primary():
            if config["mode"] == "healthy":
                self.note("local_reply")
                return
            if config["mode"] == "hold":
                try:
                    await asyncio.Event().wait()
                finally:
                    self.note("primary_released")
            raise PrimaryFailure()

        async def fallback():
            self.note("fallback")
            client = GPTLiveClient(URL, config["token"], lambda pcm, rate: False,
                                   tunnel_socket=self.root / "bridge.sock")
            async def sink(rate, pcm):
                self.note("synthetic_output")
            await stream_fallback(client, queue, sink, lambda: False)
            self.note(client.end.reason if client.end else "no_receipt")

        await route_call(primary, fallback, lambda: config["enabled"], lambda: None)


class ProcessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.mode = "cooperative"
        self.accepted = 0
        self.denied = 0
        async def bridge(request):
            if request.headers.get("Authorization") != "Bearer " + TOKEN:
                self.denied += 1
                raise web.HTTPUnauthorized()
            self.accepted += 1
            socket = web.WebSocketResponse()
            await socket.prepare(request)
            start = await socket.receive_json()
            self.assertEqual(start["speech_detector"], "caller_vad_v1")
            await socket.send_json(dict(type="started", sample_rate=24000, frame_samples=3200,
                                        speech_detector="caller_vad_v1", backend="gpt-live-1.1"))
            await socket.send_bytes(bytes(640))
            if self.mode == "cooperative":
                await socket.send_json(dict(type="end", reason="end_call", finalization_confirmed=True))
            else:
                request.transport.abort()
            return socket
        app = web.Application()
        app.router.add_get("/v1/reachy/gpt-live", bridge)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.UnixSite(self.runner, str(self.root / "bridge.sock")).start()
        self.addAsyncCleanup(self.runner.cleanup)
        self.configure("healthy")
        self.owner = VoiceProcess([
            sys.executable, "-m", "tests.voice_split.test_worker", "--fixture", str(self.root),
        ])
        self.addCleanup(self.owner.close)
        self.stop_events = []
        self.listener = self.owner.listener_factory(
            ["okay_nabu"], on_detected=lambda *_: self.owner.start(),
            on_stop=lambda name, score: self.stop_events.append((name, score)),
        )
        self.listener.start()
        await self.until(lambda: self.owner.connected)

    def configure(self, mode, enabled=True, token=TOKEN):
        (self.root / "config").write_text(json.dumps(dict(mode=mode, enabled=enabled, token=token)))

    def events(self):
        path = self.root / "events"
        return [line.split(" ", 1)[1] for line in path.read_text().splitlines()] if path.exists() else []

    async def until(self, predicate):
        async with asyncio.timeout(8):
            while not predicate():
                await asyncio.sleep(.02)

    async def call(self, expect):
        count = self.events().count(expect)
        self.owner.start()
        await self.until(lambda: self.events().count(expect) > count and not self.owner.is_active())

    async def test_stop_word_uses_guardian_stop_callback_without_opening_a_call(self):
        (self.root / "stop-word").touch()
        await self.until(lambda: self.stop_events)
        self.assertEqual(self.stop_events, [("stop", .94)])
        self.assertIsNone(self.owner.wake_id)
        self.assertFalse(self.owner.is_active())
        self.assertEqual(self.accepted, 0)
        self.assertNotIn("local_reply", self.events())

    async def test_active_stop_releases_current_call_with_idle_wake_disabled(self):
        self.configure("hold")
        self.listener.pause()
        self.listener.unload_models()
        self.owner.start()
        await self.until(lambda: "primary:None" in self.events())
        self.assertTrue(self.owner.is_active())
        (self.root / "stop-word").touch()
        await self.until(lambda: "primary_released" in self.events() and not self.owner.is_active())
        self.assertFalse((self.root / "stop-word").exists())
        self.assertEqual(self.stop_events, [])
        self.assertEqual(self.accepted, 0)
        await asyncio.sleep(.1)
        self.assertEqual(self.events().count("primary:None"), 1)

    async def test_wake_local_then_failure_only_fallback(self):
        (self.root / "wake").touch()
        await self.until(lambda: "local_reply" in self.events() and not self.owner.is_active())
        self.assertIn("primary:okay_nabu", self.events())
        self.assertEqual(self.accepted, 0)
        self.configure("failed", enabled=False)
        await self.call("primary:None")
        self.assertNotIn("fallback", self.events())
        self.configure("failed")
        await self.call("end_call")
        self.mode = "forced"
        await self.call("transport_closed")
        self.configure("failed", token="z" * 32)
        await self.call("startup_failed")
        self.assertEqual((self.accepted, self.denied), (2, 1))

    async def test_crash_recovery_one_owner_no_replayed_call(self):
        guardian_pid, original = os.getpid(), self.owner.pid
        self.configure("hold")
        self.owner.start()
        self.owner.start()
        await self.until(lambda: "primary:None" in self.events())
        with (self.root / "reachy-voice/audio.lock").open() as lock:
            with self.assertRaises(BlockingIOError):
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertEqual(self.events().count("mic_open"), 1)
        os.kill(original, signal.SIGKILL)
        await self.until(lambda: self.owner.connected and self.owner.pid not in (None, original))
        self.assertFalse(self.owner.is_active())
        self.assertEqual(self.events().count("primary:None"), 1)
        self.configure("healthy")
        await self.call("local_reply")
        self.assertEqual(os.getpid(), guardian_pid)
        print(f"Guardian fixture PID {guardian_pid}; voice {original} -> {self.owner.pid}", flush=True)

    async def test_announcement_sink_yields_to_call_and_releases_on_loss(self):
        handle = self.owner.play_async(self.root / "short.wav")
        await self.until(lambda: handle.poll() == 0)
        hold = self.owner.play_async(self.root / "hold.wav")
        await self.until(lambda: self.events().count("clip_started") == 2)
        await self.call("local_reply")
        self.assertEqual(hold.poll(), 1)
        self.assertEqual(self.events()[self.events().index("primary:None") - 1], "clip_released")
        self.assertEqual(self.events().count("clip_released"), 2)
        lost = self.owner.play_async(self.root / "hold.wav")
        await self.until(lambda: self.events().count("clip_started") == 3)
        os.kill(self.owner.pid, signal.SIGKILL)
        await self.until(lambda: lost.poll() == 1)

    async def test_planned_restart_waits_for_idle(self):
        old = self.owner.pid
        self.configure("hold")
        self.owner.start()
        await self.until(lambda: "primary:None" in self.events())
        (self.root / "reachy-voice/restart-when-idle").touch()
        await asyncio.sleep(.15)
        self.assertEqual(self.owner.pid, old)
        self.owner.stop()
        await self.until(lambda: self.owner.connected and self.owner.pid not in (None, old))
        self.assertEqual(self.events().count("primary:None"), 1)


def test_stale_stop_is_discarded_after_call_replacement(tmp_path):
    async def exercise():
        worker = Worker(object(), tmp_path / "restart")
        worker.call_id = "old"
        worker.set_stop_word("stop", .94)
        worker.call_id = "new"
        await asyncio.sleep(0)
        assert worker.stop_word is None
        worker.set_stop_word("stop", .95)
        await asyncio.sleep(0)
        assert worker.stop_word == ("new", ["stop", .95])

    asyncio.run(exercise())


def test_stop_before_call_coroutine_runs_marks_generation_ended(tmp_path):
    async def exercise():
        ports = Ports(tmp_path)
        started = asyncio.Event()

        async def converse(audio, wake_id):
            started.set()

        ports.converse = converse
        worker = Worker(ports, tmp_path / "restart")
        requested = {
            "call": "held-generation", "models": ["okay_nabu"], "wanted": False,
            "armed": False, "sleep_at": None, "tap": False, "wake_id": None,
        }
        try:
            await worker.update(requested)
            worker._record_stop_word(("held-generation", ["stop", .94]))
            reply = await worker.update(requested)
            assert reply["ended"] == "held-generation"
            assert not started.is_set()
            assert (await worker.update(requested))["ended"] == "held-generation"
            assert worker.task is None
        finally:
            await worker.stop_call()
            worker.release_input()

    asyncio.run(exercise())


if __name__ == "__main__" and "--fixture" in sys.argv:
    run(int(sys.argv[-1]), Ports(sys.argv[-2]), sys.argv[-2])
elif __name__ == "__main__":
    unittest.main()
