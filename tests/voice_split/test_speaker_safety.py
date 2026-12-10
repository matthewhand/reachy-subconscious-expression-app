"""Exercise playback admission and interruption with synthetic PCM."""

import asyncio
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from reachy_subconscious_expression_app.conversation import haru_client, voice_audio
from reachy_subconscious_expression_app.conversation.voice_audio import Speaker
from reachy_subconscious_expression_app.conversation.voice_worker import production_ports


@pytest.fixture
def playback(monkeypatch, tmp_path):
    state = tmp_path / "guardian.json"
    latch = tmp_path / "estop"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(state))
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_STALE_S", "20")
    monkeypatch.setenv("REACHY_ESTOP_LATCH_FILE", str(latch))
    monkeypatch.setenv("REACHY_ESTOP_PERSIST", "1")
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "1")
    monkeypatch.setenv("REACHY_SLEEP_LOCK_FILE", str(tmp_path / "sleep"))
    monkeypatch.setenv("REACHY_TIMED_SLEEP_FILE", str(tmp_path / "timed-sleep"))
    device = Mock()
    return state, latch, device, Speaker(device)


@pytest.mark.parametrize("invalid", [
    None,
    {"updated_at": 0},
    {"updated_at": None},
    {"online": False},
    {"state": "SLEEPING"},
    {"guard_mode_engaged": True},
    {"sleep_locked": True},
    {"motor_estop": True},
])
def test_playback_denied_without_live_unlocked_guardian(playback, invalid):
    state, _, device, speaker = playback
    if invalid is not None:
        state.write_text(json.dumps(
            {"state": "IDLE", "online": True, "updated_at": time.time()} | invalid
        ))
    assert not asyncio.run(speaker.play(24000, bytes(32)))
    device.RawOutputStream.assert_not_called()


def test_latch_transition_aborts_queued_speaker_output(playback):
    state, latch, device, speaker = playback
    state.write_text(json.dumps({"state": "LISTENING", "online": True, "updated_at": time.time()}))
    stream = device.RawOutputStream.return_value
    stream.write_available = 2048
    stream.write.side_effect = lambda _: latch.touch()
    assert not asyncio.run(speaker.play(24000, bytes(8192)))
    stream.start.assert_called_once()
    stream.write.assert_called_once_with(bytes(4096))
    stream.abort.assert_called_once()
    stream.close.assert_called_once()
    assert speaker.output is None


def test_pinned_haru_blocks_lan_when_saved_scope_is_device(monkeypatch, tmp_path):
    settings = tmp_path / "settings.json"
    settings.write_text('{"processing_scope":"device","voice_mode":"auto"}')
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(settings))
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "cloud")
    monkeypatch.setenv("REACHY_HARU_ENABLED", "1")
    monkeypatch.setenv("REACHY_HARU_URL", "ws://192.0.2.20/v1/dialogue")
    dial = AsyncMock()
    monkeypatch.setattr(haru_client, "start_for_conversation", dial)
    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "webrtcvad", SimpleNamespace())

    async def run():
        await production_ports().converse(asyncio.Queue())

    asyncio.run(run())
    dial.assert_not_called()


@pytest.mark.parametrize("sample, muted", [(0, False), (2500, True)])
def test_fallback_echo_gate_tracks_audible_playback(monkeypatch, playback, sample, muted):
    state, _, device, _ = playback
    state.write_text(json.dumps({"state": "LISTENING", "online": True, "updated_at": time.time()}))
    remote = sample.to_bytes(2, "little") * 3200
    speech = b"\xc4\x09" * 320
    client = SimpleNamespace(ready=True, pending_playback=False, start=AsyncMock(return_value=True),
                             stop=AsyncMock())
    monkeypatch.setenv("REACHY_GPT_LIVE_FALLBACK_FROM", "haru")
    monkeypatch.setattr(voice_audio, "permitted_bridge", lambda **_: ("synthetic", "synthetic"))
    monkeypatch.setattr(voice_audio, "GPTLiveClient", lambda *_, **__: client)
    monkeypatch.setattr(voice_audio.voice_mode, "haru_enabled", lambda: True)
    monkeypatch.setattr(voice_audio.voice_mode, "haru_url", lambda: "ws://127.0.0.1/v1/dialogue")
    monkeypatch.setattr(voice_audio.voice_mode, "record_voice_path", Mock())
    monkeypatch.setattr(haru_client, "start_for_conversation", AsyncMock(return_value=False))
    monkeypatch.setattr(haru_client, "stop_for_conversation", AsyncMock())
    monkeypatch.setitem(sys.modules, "sounddevice", device)
    monkeypatch.setitem(sys.modules, "webrtcvad", SimpleNamespace(Vad=lambda _: Mock()))

    async def run():
        queue = asyncio.Queue()
        processed = asyncio.Event()
        stream = device.RawOutputStream.return_value
        stream.write_available = 4096
        stream.write.side_effect = lambda _: queue.put_nowait(speech)
        stream.samplerate = 24000

        async def take_remote_pcm():
            if not stream.write.called:
                return 24000, remote
            await processed.wait()
            return None

        def feed(frame, *, mute):
            assert frame == speech
            client.ready = False
            client.actual_mute = mute
            processed.set()

        client.take_remote_pcm = take_remote_pcm
        client.feed = feed
        await asyncio.wait_for(production_ports().converse(queue), 2)

    asyncio.run(run())
    assert client.actual_mute is muted
    client.stop.assert_awaited_once()
