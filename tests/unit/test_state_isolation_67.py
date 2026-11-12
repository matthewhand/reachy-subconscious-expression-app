"""Issue #67 — the suite must never touch the operator's real state dir."""
from __future__ import annotations

from reachy_subconscious_expression_app.behaviours import listening, sleep_lock


def test_import_time_state_paths_are_redirected_into_tmp(tmp_path):
    assert str(listening.LISTENING_FILE).startswith(str(tmp_path))
    assert str(listening.PREV_FILE).startswith(str(tmp_path))


def test_toggling_listening_in_a_test_cannot_deafen_the_real_robot(tmp_path):
    listening.set_enabled(False)
    assert listening.enabled() is False
    assert (tmp_path / "xdg-state" / "reachy" / "listening").exists()
    assert str(sleep_lock.lock_file()).startswith(str(tmp_path)) or \
        "REACHY_SLEEP_LOCK_FILE" in __import__("os").environ
