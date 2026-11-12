"""Chat volume re-assert generation token + silence latch (issue #53)."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.audio import volume as volume_mod
from reachy_subconscious_expression_app.audio.volume import VolumeController


class RecordingVol:
    def __init__(self, pct: int = 20):
        self.pct = pct
        self.ops: list[tuple] = []

    def current_percent(self):
        return self.pct

    def set_percent(self, p):
        self.ops.append(("set", p))
        self.pct = int(p)
        return True

    def restore_full(self):
        volume_mod.set_chat_user_muted(False)
        self.ops.append(("restore_full", self.pct))
        self.pct = 100
        return True


def _make_guardian(vol: RecordingVol):
    """Minimal stand-in exercising the chat-volume methods on Guardian."""
    from reachy_subconscious_expression_app.guardian import orchestrator as orch

    # Build a bare object with just the methods/attrs we need.
    g = SimpleNamespace()
    g._volume = vol
    g._pre_chat_volume = None
    g._chat_volume_gen = 0
    g._stop = threading.Event()
    g._volume_fade_cancel = threading.Event()
    g._chat_active_flag = True
    g.CHAT_LIVE_TIMEOUT_S = 0.0
    g.CHAT_VOLUME_REASSERT_S = 0.05
    g._chat_active = lambda: g._chat_active_flag
    # Bind real methods
    g._chat_volume_up = orch.Guardian._chat_volume_up.__get__(g, type(g))
    g._chat_volume_reassert = orch.Guardian._chat_volume_reassert.__get__(g, type(g))
    g._chat_volume_restore = orch.Guardian._chat_volume_restore.__get__(g, type(g))
    return g


def test_hangup_restore_not_undone_by_orphan_reassert(monkeypatch):
    volume_mod.set_chat_user_muted(False)
    vol = RecordingVol(20)
    g = _make_guardian(vol)
    # Speed up: no live wait
    g.CHAT_LIVE_TIMEOUT_S = 0.0
    g.CHAT_VOLUME_REASSERT_S = 0.2

    g._chat_volume_up("test")
    assert vol.pct == 100
    # Simulate hang-up while reassert thread may be mid-cycle
    time.sleep(0.05)
    g._chat_active_flag = False
    g._chat_volume_restore("hangup")
    assert vol.pct == 20
    # Give orphan thread time to misbehave if generation token is broken
    time.sleep(0.35)
    assert vol.pct == 20, f"orphan reassert undid restore: ops={vol.ops}"


def test_silence_latch_blocks_reassert(monkeypatch):
    volume_mod.set_chat_user_muted(False)
    vol = RecordingVol(100)
    g = _make_guardian(vol)
    g.CHAT_LIVE_TIMEOUT_S = 0.0
    g.CHAT_VOLUME_REASSERT_S = 0.05
    g._chat_volume_up("test")
    # Model hush
    volume_mod.set_chat_user_muted(True)
    vol.set_percent(0)
    time.sleep(0.2)
    assert vol.pct == 0, f"reassert undid silence: ops={vol.ops}"
    g._chat_active_flag = False
    g._chat_volume_restore("hangup")
    volume_mod.set_chat_user_muted(False)


def test_stop_conversation_flushes_media(monkeypatch):
    from reachy_subconscious_expression_app.guardian import orchestrator as orch

    flushed = []

    class FakeAudio:
        def clear_player(self):
            flushed.append("clear_player")

    class FakeMedia:
        audio = FakeAudio()

    class FakeReachy:
        media = FakeMedia()

    g = SimpleNamespace()
    g.conscious = SimpleNamespace(stop=MagicMock())
    g._reachy = FakeReachy()
    g._pre_chat_volume = None
    g._chat_volume_gen = 0
    g._volume = RecordingVol(100)
    g._chat_volume_restore = orch.Guardian._chat_volume_restore.__get__(g, type(g))
    # Bind _stop_conversation
    orch.Guardian._stop_conversation(g, reason="test")
    assert flushed == ["clear_player"]
    g.conscious.stop.assert_called_once()
