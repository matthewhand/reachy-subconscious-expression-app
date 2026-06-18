"""Contract tests for the Guard-mode extensions to live_contracts.py (M86).

No motors, no network — pure file-contract behaviour. The contract paths are
redirected into ``tmp_path`` via the documented env vars so a test never
touches the live robot's channels.
"""

from __future__ import annotations

import importlib
import json
import os

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "frame.jpg"))
    yield


# --- guard_mode_engaged in guardian state -------------------------------


def test_guard_mode_engaged_roundtrips():
    assert lc.write_guardian_state("LISTENING", guard_mode_engaged=True)
    got = lc.read_guardian_state()
    assert got["guard_mode_engaged"] is True
    # Every existing field still present + unaffected.
    assert got["state"] == "LISTENING"
    assert got["wake_word_armed"] is True
    assert got["since_ts"] <= got["updated_at"]


def test_guard_mode_defaults_false_when_not_passed():
    # Existing callers that never pass the new kwarg keep working unchanged.
    assert lc.write_guardian_state("IDLE")
    got = lc.read_guardian_state()
    assert got["guard_mode_engaged"] is False
    assert got["state"] == "IDLE"


def test_guard_mode_absent_key_reads_as_false():
    # An old (pre-M86) state file has no guard_mode_engaged key at all.
    p = lc.guardian_state_file()
    p.write_text(
        json.dumps(
            {
                "state": "SLEEPING",
                "wake_word_armed": False,
                "since_ts": 1000.0,
                "updated_at": 1000.0,
            }
        )
    )
    got = lc.read_guardian_state()
    assert got["guard_mode_engaged"] is False
    # The legacy fields are untouched.
    assert got["state"] == "SLEEPING"
    assert got["wake_word_armed"] is False
    assert got["since_ts"] == 1000.0


def test_guard_mode_explicit_false_roundtrips():
    assert lc.write_guardian_state("MUTED", guard_mode_engaged=False)
    assert lc.read_guardian_state()["guard_mode_engaged"] is False


# --- camera frame contract ----------------------------------------------


def test_camera_frame_roundtrip_identical_bytes():
    blob = bytes(range(256)) * 8  # not valid UTF-8 — exercises binary path
    assert lc.write_camera_frame(blob)
    assert lc.read_camera_frame() == blob


def test_camera_frame_missing_reads_none():
    assert lc.read_camera_frame() is None


def test_camera_frame_overwrite_is_atomic_no_partial():
    # After overwriting, the reader sees exactly the new frame, never a mix,
    # and no stray .tmp file is left behind in the channel directory.
    assert lc.write_camera_frame(b"first-frame-bytes")
    assert lc.write_camera_frame(b"second")
    assert lc.read_camera_frame() == b"second"
    leftovers = list(lc.camera_frame_file().parent.glob(".lc-*.tmp"))
    assert leftovers == []


def test_camera_frame_read_of_unreadable_is_none(monkeypatch, tmp_path):
    # Point at a directory path: read_bytes() raises OSError -> None, no crash.
    bad = tmp_path / "a_dir"
    bad.mkdir()
    assert lc.read_camera_frame(path=bad) is None


# --- env override of request / state / camera paths ---------------------


def test_request_file_honours_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom-req.txt"
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(target))
    assert lc.guardian_request_file() == target
    lc.write_guardian_request(lc.VERB_ENTER_GUARD)
    assert target.exists()


def test_state_file_honours_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom-state.json"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(target))
    assert lc.guardian_state_file() == target
    lc.write_guardian_state("IDLE")
    assert target.exists()


def test_camera_file_honours_env_override(tmp_path, monkeypatch):
    target = tmp_path / "custom-frame.jpg"
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(target))
    assert lc.camera_frame_file() == target
    lc.write_camera_frame(b"x")
    assert target.exists()


def test_module_constant_camera_frame_file_picks_up_preimport_env(monkeypatch):
    # The bare CAMERA_FRAME_FILE constant is resolved from the env at import;
    # set it then reload to confirm a test can isolate via the constant too.
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", "/tmp/preimport-frame.jpg")
    reloaded = importlib.reload(lc)
    try:
        from pathlib import Path

        assert reloaded.CAMERA_FRAME_FILE == Path("/tmp/preimport-frame.jpg")
    finally:
        # Restore the canonical module object for any later tests.
        monkeypatch.delenv("REACHY_CAMERA_FRAME_FILE", raising=False)
        importlib.reload(reloaded)


# --- guard control verbs -------------------------------------------------


def test_guard_verbs_defined_and_known():
    assert lc.VERB_ENTER_GUARD == "enter_guard"
    assert lc.VERB_EXIT_GUARD == "exit_guard"
    assert lc.VERB_ENTER_GUARD in lc.KNOWN_VERBS
    assert lc.VERB_EXIT_GUARD in lc.KNOWN_VERBS


def test_guard_verbs_roundtrip_through_request_channel():
    lc.write_guardian_request(lc.VERB_ENTER_GUARD)
    assert lc.consume_guardian_request() == "enter_guard"
    lc.write_guardian_request(lc.VERB_EXIT_GUARD)
    assert lc.consume_guardian_request() == "exit_guard"
