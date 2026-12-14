"""Exercise the production route selector with synthetic audio and primary providers."""
import time
import asyncio
from contextlib import ExitStack
import os
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import numpy as np

from reachy_subconscious_expression_app.conversation import voice_audio


class Routing(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, fail=False, configured=False):
        played = asyncio.Event()
        observations = []
        primary_session = SimpleNamespace(path="local", mode="local", fail_closed=False)

        class Handler:
            def __init__(self, deps):
                assert deps is None
                self._voice_session = primary_session
                self.once = True
            async def start_up(self):
                self._voice_session = SimpleNamespace(fail_closed=fail)
                assert self._think_cue_policy() == "skip"
                assert not await self._maybe_sleep_intent("mock")
                assert "voice_only" in await self._dispatch_registry_tool("set_mode", "{}")
                observations.append("primary_started")
            async def emit(self):
                if self.once:
                    self.once = False
                    return 24000, np.array([1000, 1000], dtype="<i2")
                await asyncio.Event().wait()
            async def shutdown(self):
                observations.append("primary_closed")

        class Output:
            write_available = 2048

            def __init__(self, **kwargs): self.samplerate = kwargs["samplerate"]
            def start(self): pass
            def write(self, pcm):
                assert pcm == bytes([232, 3, 232, 3])
                played.set()
            def abort(self): pass
            def close(self): pass

        class FailedAuth:
            def __init__(self, *args, **kwargs): pass
            async def start(self):
                observations.append("cloud_attempt")
                return False
            async def stop(self): pass

        from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
        from reachy_subconscious_expression_app.core import live_contracts
        with ExitStack() as stack:
            stack.enter_context(patch.dict(sys.modules, {
                "reachy_subconscious_expression_app.conversation.local_pipeline":
                    SimpleNamespace(LocalPipelineHandler=Handler),
                "sounddevice": SimpleNamespace(RawOutputStream=Output),
                "webrtcvad": SimpleNamespace(Vad=lambda _: SimpleNamespace(is_speech=lambda *_: False)),
            }))
            stack.enter_context(patch.dict(os.environ, {"REACHY_GPT_LIVE_FALLBACK_FROM": "local" if configured else ""}))
            resolve = stack.enter_context(patch.object(voice_audio.voice_mode, "resolve_session", return_value=primary_session))
            stack.enter_context(patch.object(voice_audio, "permitted_bridge", return_value=("fixture", "fixture")))
            stack.enter_context(patch.object(voice_audio, "GPTLiveClient", FailedAuth))
            stack.enter_context(patch.object(estop_latch, "is_latched", return_value=False))
            stack.enter_context(patch.object(sleep_lock, "is_locked", return_value=False))
            stack.enter_context(patch.object(live_contracts, "read_guardian_state", side_effect=lambda _path=None: {
                    "state": "IDLE", "online": True, "updated_at": time.time(),
                }))
            task = asyncio.create_task(voice_audio.AudioPorts().converse(asyncio.Queue(), "okay_nabu"))
            try:
                if fail:
                    await asyncio.wait_for(task, 2)
                else:
                    wait = asyncio.create_task(played.wait())
                    try:
                        done, _ = await asyncio.wait((task, wait), timeout=2, return_when=asyncio.FIRST_COMPLETED)
                        if task in done:
                            task.result()
                        self.assertTrue(played.is_set())
                    finally:
                        wait.cancel()
                        await asyncio.gather(wait, return_exceptions=True)
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            resolve.assert_called_once_with(wake_id="okay_nabu")
        return observations

    async def test_healthy_primary_with_fallback_configured(self):
        self.assertEqual(await self.exercise(configured=True), ["primary_started", "primary_closed"])

    async def test_failed_primary_without_opt_in(self):
        self.assertEqual(await self.exercise(fail=True), ["primary_started", "primary_closed"])

    async def test_failed_primary_closed_before_single_cloud_attempt(self):
        self.assertEqual(await self.exercise(fail=True, configured=True),
                         ["primary_started", "primary_closed", "cloud_attempt"])


if __name__ == "__main__":
    unittest.main()
