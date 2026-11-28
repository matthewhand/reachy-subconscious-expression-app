"""Local pipeline routes mic + playback through the Haru client (issue #273)."""

from __future__ import annotations

import asyncio
import importlib
import sys

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import haru_client as hc
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import user_settings as us

from test_pipecat_fast_path import _stub_modules, _handler  # noqa: E402

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


@pytest.fixture
def lp(monkeypatch, tmp_path):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "voice-path.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    vm.clear_session_override()
    vm.clear_voice_path()
    us._cache["key"] = None
    us._cache["data"] = {}
    hc.reset_for_tests()


def _haru_session():
    return vm.VoiceSession(mode=vm.MODE_HARU, path=vm.PATH_HARU, speak=None,
                           fail_closed=False)


async def test_haru_turn_skips_local_stt_and_llm(lp):
    h = _handler(lp)
    h._voice_session = _haru_session()
    called = []

    async def boom(*a, **k):
        called.append("x")

    h._transcribe_audio = boom
    h._run_llm_and_tts = boom
    await h._process_turn(b"\x00\x00" * 320)
    assert called == []


async def test_haru_think_cue_is_head_only(lp):
    h = _handler(lp)
    h._voice_session = _haru_session()
    assert h._think_cue_policy() == "motion"


async def test_mic_frames_feed_the_haru_client(lp, monkeypatch):
    fed = []
    monkeypatch.setattr(hc, "feed", lambda pcm, mute=False: fed.append((len(pcm), mute)))
    h = _handler(lp)
    h._voice_session = _haru_session()
    audio = (np.sin(np.arange(1600) / 5.0) * 2000).astype(np.int16)
    await h.receive((16000, audio.reshape(1, -1)))
    assert fed and all(n == 640 for n, _ in fed)


async def test_prime_starts_haru_and_pump_plays_frames(lp, monkeypatch):
    class _Client:
        ready = True
        _closed = False

        def __init__(self):
            self.items = [(24000, (np.full(3200, 4000, dtype=np.int16)).tobytes())]

        async def take_remote_pcm(self, timeout=0.1):
            if self.items:
                return self.items.pop(0)
            await asyncio.sleep(timeout)
            return None

        def drop_remote_pcm(self):
            self.items.clear()

    client = _Client()
    started = []

    async def fake_start():
        started.append(True)
        return True

    monkeypatch.setenv(vm.HARU_ENABLE_ENV, "1")
    monkeypatch.setenv(vm.HARU_URL_ENV, "wss://haru-host.lan/v1/dialogue")
    us.set_value("processing_scope", "lan")
    monkeypatch.setattr(hc, "start_for_conversation", fake_start)
    monkeypatch.setattr(hc, "get_client", lambda: client)

    async def ok_ready(timeout=None):
        return True

    monkeypatch.setattr(hc, "wait_until_ready", ok_ready)
    vm.set_mode("haru")
    vm.clear_session_override()
    h = _handler(lp)
    h._running = True
    monkeypatch.setattr(h, "_playback_allowed", lambda: True)
    await h._prime_voice_mode()
    assert started == [True]
    assert h._voice_session.path == vm.PATH_HARU
    for _ in range(50):
        if not h.output_queue.empty():
            break
        await asyncio.sleep(0.02)
    assert not h.output_queue.empty()
    h._running = False
    await asyncio.sleep(0.15)


async def test_prime_fails_closed_when_haru_not_ready(lp, monkeypatch):
    async def fake_start():
        return False

    async def not_ready(timeout=None):
        return False

    monkeypatch.setenv(vm.HARU_ENABLE_ENV, "1")
    monkeypatch.setenv(vm.HARU_URL_ENV, "wss://haru-host.lan/v1/dialogue")
    us.set_value("processing_scope", "lan")
    monkeypatch.setattr(hc, "start_for_conversation", fake_start)
    monkeypatch.setattr(hc, "wait_until_ready", not_ready)
    vm.set_mode("haru")
    vm.clear_session_override()
    h = _handler(lp)
    spoken = []

    async def speak(line, *a, **k):
        spoken.append(line)

    h._stream_tts_sentence = speak
    await h._prime_voice_mode()
    assert h._voice_session.path == vm.PATH_HARU_UNAVAILABLE
    assert h._voice_session.fail_closed is True
    assert spoken == []
