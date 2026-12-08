"""Exercise playback admission and interruption with synthetic PCM."""

import asyncio
import json
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from reachy_subconscious_expression_app.conversation import haru_client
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
