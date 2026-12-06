"""The split listener defers re-arming and individual wake events to Guardian."""
from contextlib import ExitStack
from datetime import datetime
import json
from pathlib import Path
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from reachy_subconscious_expression_app.audio import night_volume
from reachy_subconscious_expression_app.behaviours import listening, sleep_lock
from reachy_subconscious_expression_app.guardian import orchestrator
from reachy_subconscious_expression_app.guardian.voice_process import VoiceProcess


class WakeResume(unittest.TestCase):
    def test_pause_resume_uses_current_guardian_policy(self):
        owner = VoiceProcess()
        owner.connected = True
        guard = Mock()
        guard._guard_mode_active = False
        guard._motor_estop = threading.Event()
        guard.state.current = orchestrator.State.SLEEPING
        guard._statue = False
        guard._chat_active.return_value = False
        guard._sleep_locked.return_value = False
        owner.wake_allowed = lambda: orchestrator.Guardian._wake_word_allowed(guard) and listening.enabled()
        with patch.object(sleep_lock, "pause_listener", return_value=False), patch.object(listening, "enabled", return_value=True) as master:
            listener = owner.listener_factory(["okay_nabu"], Mock())
            listener.pause()
            self.assertFalse(listener.is_armed())
            for off in ("guard", "estop", "active", "master"):
                with self.subTest(off=off):
                    guard._guard_mode_active = off == "guard"
                    (guard._motor_estop.set if off == "estop" else guard._motor_estop.clear)()
                    guard.state.current = orchestrator.State.IDLE if off == "active" else orchestrator.State.SLEEPING
                    master.return_value = off != "master"
                    listener.resume()
                    self.assertFalse(listener.is_armed())
            master.return_value = True
            listener.resume()
            self.assertTrue(listener.is_armed())
            owner.connected = False
            self.assertFalse(listener.is_armed())

    def test_scheduled_lock_rejects_wake_until_0730(self):
        guard = Mock()
        guard.state.current = orchestrator.State.SLEEPING
        guard._motor_estop = threading.Event()
        guard._wake_router.route.return_value = None
        word = "okay_nabu"
        with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
            config = Path(root) / "night-volume.json"
            config.write_text(json.dumps(dict(enabled=True, start="19:00", end="07:30")))
            stack.enter_context(patch.object(night_volume, "STATE_FILE", config))
            stack.enter_context(patch.object(orchestrator.live_contracts, "append_wake_event"))
            stack.enter_context(patch.object(orchestrator.wake_gating, "accept_wake", return_value=True))
            from reachy_subconscious_expression_app.conversation import realtime_guard
            stack.enter_context(patch.object(realtime_guard, "wants_realtime_chat", return_value=False))
            guard._stop = threading.Event()
            guard._lifecycle_lock = threading.RLock()
            with patch.object(sleep_lock, "scope", return_value="scheduled"), patch.object(sleep_lock, "is_regular_locked", side_effect=lambda: guard._sleep_locked.return_value), patch.object(sleep_lock, "unlock") as unlock:
                def unlock_fixture(reason):
                    guard._sleep_locked.return_value = False
                    return True
                unlock.side_effect = unlock_fixture
                for moment, reject in ((datetime(2026, 12, 5, 19, 0), True), (datetime(2026, 12, 6, 7, 29, 59), True), (datetime(2026, 12, 6, 7, 30), False)):
                    guard._sleep_locked.return_value = True
                    with self.subTest(moment=moment), patch.object(sleep_lock, "datetime", SimpleNamespace(now=lambda: moment)):
                        orchestrator.Guardian._reconcile_scheduled_sleep_lock(guard)
                        orchestrator.Guardian._on_wake_event(guard, word, 0.95, simulated=True)
                        self.assertEqual(guard._handle_expressive_chat_wake.called, not reject)
                        self.assertEqual(guard._note_sleep_lock_block.called, reject)
                        guard._handle_expressive_chat_wake.reset_mock()
                        guard._note_sleep_lock_block.reset_mock()
            unlock.assert_called_once_with("schedule:window-ended")
            guard._arm_wake_word.assert_called_once_with()
