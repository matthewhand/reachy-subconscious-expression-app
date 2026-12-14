"""Contract tests for live_contracts.py (M59 foundation).

No motors, no network — pure file-contract behavior. Every test redirects
the contract paths into ``tmp_path`` via the documented env vars.
"""

from __future__ import annotations

import json
import os
import threading
import time

import pytest

from reachy_subconscious_expression_app.core import live_contracts as lc


@pytest.fixture(autouse=True)
def _isolate_paths(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("REACHY_CONV_BACKEND_FILE", str(tmp_path / "conv.json"))
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "voice-path.json"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.setenv("REACHY_LOOK_AT_REQUEST_FILE", str(tmp_path / "look-req.json"))
    monkeypatch.setenv("REACHY_LOOK_AT_RESULT_FILE", str(tmp_path / "look-res.json"))
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "cam.jpg"))
    yield


# --- guardian state -----------------------------------------------------


def test_guardian_state_roundtrip():
    assert lc.read_guardian_state() is None
    assert lc.write_guardian_state("LISTENING", wake_word_armed=True)
    got = lc.read_guardian_state()
    assert got["state"] == "LISTENING"
    assert got["wake_word_armed"] is True
    assert got["since_ts"] <= got["updated_at"]


def test_guardian_state_explicit_since_ts():
    lc.write_guardian_state("SLEEPING", wake_word_armed=False, since_ts=1000.0)
    got = lc.read_guardian_state()
    assert got["since_ts"] == 1000.0
    assert got["wake_word_armed"] is False


def test_guardian_state_corrupt_returns_none():
    lc.guardian_state_file().write_text("{not json")
    assert lc.read_guardian_state() is None


def test_guardian_state_lockon_defaults_off():
    # A publish that omits the lock-on fields reads back as not-tracking.
    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    got = lc.read_guardian_state()
    assert got["guard_locked_on"] is False
    assert got["guard_tracked_label"] is None


def test_guardian_state_lockon_roundtrip():
    lc.write_guardian_state(
        "IDLE", guard_mode_engaged=True,
        guard_locked_on=True, guard_tracked_label="person")
    got = lc.read_guardian_state()
    assert got["guard_locked_on"] is True
    assert got["guard_tracked_label"] == "person"


def test_guardian_state_lockon_label_empty_normalises_to_none():
    lc.write_guardian_state(
        "IDLE", guard_locked_on=True, guard_tracked_label="")
    got = lc.read_guardian_state()
    assert got["guard_tracked_label"] is None


def test_guardian_state_pre_lockon_file_reads_back_defaults():
    # A state file written before the lock-on fields existed setdefaults cleanly.
    lc.guardian_state_file().write_text(
        '{"state": "IDLE", "wake_word_armed": true}')
    got = lc.read_guardian_state()
    assert got["guard_locked_on"] is False
    assert got["guard_tracked_label"] is None
    assert got["guard_mode_engaged"] is False
    assert got["guard_body_yaw"] is None
    assert got["guard_yaw_extent"] is None


def test_guardian_state_position_roundtrip():
    lc.write_guardian_state(
        "IDLE", guard_mode_engaged=True,
        guard_body_yaw=0.123, guard_yaw_extent=0.59)
    got = lc.read_guardian_state()
    assert got["guard_body_yaw"] == 0.123
    assert got["guard_yaw_extent"] == 0.59


def test_guardian_state_position_defaults_none():
    lc.write_guardian_state("IDLE", guard_mode_engaged=True)
    got = lc.read_guardian_state()
    assert got["guard_body_yaw"] is None
    assert got["guard_yaw_extent"] is None


# --- transcript feed ----------------------------------------------------


def test_transcript_append_and_read():
    assert lc.read_transcript_events() == []
    lc.append_transcript_event(
        text="turn on the lights",
        intent="clarify",
        primitives=["head_tilt_roll"],
        intensity=0.5,
        model="google/gemma-4-26B-A4B-it",
        latency_s=2.1,
    )
    events = lc.read_transcript_events()
    assert len(events) == 1
    e = events[0]
    assert e["text"] == "turn on the lights"
    assert e["intent"] == "clarify"
    assert e["primitives"] == ["head_tilt_roll"]
    assert e["model"] == "google/gemma-4-26B-A4B-it"
    assert e["role"] == "user"


def test_transcript_defaults_for_uncategorised():
    lc.append_transcript_event(text="hello")
    e = lc.read_transcript_events()[0]
    assert e["primitives"] == []
    assert e["intent"] is None
    assert e["intensity"] is None


def test_transcript_is_bounded(monkeypatch):
    monkeypatch.setattr(lc, "MAX_TRANSCRIPT_LINES", 5)
    for i in range(12):
        lc.append_transcript_event(text=f"msg {i}")
    events = lc.read_transcript_events()
    assert len(events) == 5
    assert events[0]["text"] == "msg 7"
    assert events[-1]["text"] == "msg 11"


def test_transcript_limit_and_since():
    base = time.time()
    for i in range(5):
        lc.append_transcript_event(text=f"m{i}", ts=base - (10 - i))
    assert len(lc.read_transcript_events(limit=2)) == 2
    # since_s window: only the last couple fall inside a 7s window
    recent = lc.read_transcript_events(since_s=7.0)
    assert all(r["text"] in {"m3", "m4"} for r in recent)


def test_transcript_skips_malformed_lines():
    p = lc.transcript_file()
    p.write_text('{"ts": 1, "text": "ok"}\nNOT JSON\n{"ts": 2, "text": "ok2"}\n')
    events = lc.read_transcript_events()
    assert [e["text"] for e in events] == ["ok", "ok2"]


def test_transcript_missing_file_is_empty():
    assert lc.read_transcript_events(since_s=10, limit=5) == []


# --- conv backend -------------------------------------------------------


def test_conv_backend_roundtrip():
    assert lc.read_conv_backend() is None
    lc.write_conv_backend(
        backend="huggingface",
        display="Hugging Face",
        model="some-model",
        connection_mode="deployed",
    )
    got = lc.read_conv_backend()
    assert got["backend"] == "huggingface"
    assert got["display"] == "Hugging Face"
    assert got["connection_mode"] == "deployed"


def test_voice_path_roundtrip_and_live_pid_survives_90s():
    assert lc.read_voice_path() is None
    assert lc.published_voice_path() == "local (configured)"
    assert lc.write_voice_path(
        "pipecat_unavailable", reason="handshake timeout",
    )
    got = lc.read_voice_path()
    assert got["voice_path"] == "pipecat_unavailable"
    assert got["reason"] == "handshake timeout"
    assert got["pid"] == os.getpid()
    assert isinstance(got["updated_at"], float)
    assert lc.published_voice_path() == "pipecat_unavailable"
    # Repro: a 90 s conversation used to flip to unknown at stale_s=60.
    # Writer pid is this process, so the live path stays visible.
    lc.write_voice_path(
        "pipecat", reason="ready", updated_at=time.time() - 90,
    )
    snap = lc.read_voice_path(stale_s=60)
    assert snap["voice_path"] == "pipecat"
    assert lc.published_voice_path(stale_s=60) == "pipecat"


def test_voice_path_dead_pid_shows_configured():
    lc.write_voice_path(
        "pipecat", reason="ready", updated_at=time.time() - 90, pid=999999,
    )
    stale = lc.read_voice_path(stale_s=60)
    assert stale["voice_path"] == "unknown"
    assert stale["reason"] == "stale"
    assert lc.published_voice_path(stale_s=60) == "local (configured)"


def test_voice_path_missing_or_corrupt_shows_configured():
    assert lc.read_voice_path() is None
    assert lc.published_voice_path() == "local (configured)"
    lc.voice_path_file().write_text("{not json")
    assert lc.read_voice_path() is None
    assert lc.published_voice_path() == "local (configured)"


def test_voice_path_configured_label_follows_voice_mode(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.conversation import voice_mode as vm
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us-vp.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    vm.set_mode(vm.MODE_PIPECAT)
    assert lc.published_voice_path() == "pipecat (configured)"
    vm.set_mode(vm.MODE_DIARIZE)
    assert lc.published_voice_path() == "diarize (configured)"
    vm.clear_session_override()
    vm.clear_voice_path()
    us._cache["key"] = None
    us._cache["data"] = {}


# --- conv pidfile -------------------------------------------------------


def test_conv_pid_roundtrip_and_clear():
    assert lc.read_conv_pid() is None
    lc.write_conv_pid(4242)
    assert lc.read_conv_pid() == 4242
    lc.clear_conv_pid()
    assert lc.read_conv_pid() is None


def test_conv_pid_defaults_to_getpid():
    lc.write_conv_pid()
    assert lc.read_conv_pid() == os.getpid()


def test_conv_pid_garbage_returns_none():
    lc.conv_pidfile().write_text("not-a-pid")
    assert lc.read_conv_pid() is None


# --- control channel ----------------------------------------------------


def test_guardian_request_write_consume():
    assert lc.consume_guardian_request() is None
    assert lc.write_guardian_request(lc.VERB_KILL_MOTORS)
    assert lc.consume_guardian_request() == "kill_motors"
    # consumed → gone
    assert lc.consume_guardian_request() is None


def test_known_verbs_present():
    assert lc.VERB_KILL_MOTORS in lc.KNOWN_VERBS
    assert lc.VERB_TERMINATE_CONV in lc.KNOWN_VERBS
    assert lc.VERB_SLEEP in lc.KNOWN_VERBS
    assert lc.VERB_WAKE in lc.KNOWN_VERBS
    assert lc.VERB_SIMULATE_WAKE in lc.KNOWN_VERBS  # M71
    assert lc.VERB_STATUE_REST in lc.KNOWN_VERBS  # issue #89


def test_simulate_wake_arg_roundtrip():
    """M71 — verb + model arg survives write → consume_full."""
    assert lc.write_guardian_request(lc.VERB_SIMULATE_WAKE, arg="okay_nabu")
    verb, arg = lc.consume_guardian_request_full()
    assert verb == "simulate_wake"
    assert arg == "okay_nabu"
    # consumed → gone
    assert lc.consume_guardian_request_full() == (None, None)


def test_simulate_wake_bare_verb_via_legacy_consume():
    """The bare-verb consumer strips the inline arg (back-compat shape)."""
    assert lc.write_guardian_request(lc.VERB_SIMULATE_WAKE, arg="hey_luna")
    assert lc.consume_guardian_request() == "simulate_wake"


def test_argless_write_has_no_colon():
    """The 4 legacy verbs (no arg) round-trip unchanged through consume_full."""
    assert lc.write_guardian_request(lc.VERB_KILL_MOTORS)
    verb, arg = lc.consume_guardian_request_full()
    assert verb == "kill_motors"
    assert arg is None


def test_guardian_request_queue_fifo_not_last_writer_wins():
    """Rapid multi-verb sequences must not drop earlier verbs."""
    assert lc.write_guardian_request(lc.VERB_EXIT_GUARD)
    assert lc.write_guardian_request(lc.VERB_WAKE)
    assert lc.write_guardian_request(lc.VERB_TERMINATE_CONV)
    assert lc.peek_guardian_request_queue() == [
        "exit_guard", "wake", "terminate_conv",
    ]
    assert lc.consume_guardian_request() == "exit_guard"
    assert lc.consume_guardian_request() == "wake"
    assert lc.consume_guardian_request() == "terminate_conv"
    assert lc.consume_guardian_request() is None
    assert lc.peek_guardian_request_queue() == []


# --- atomicity / no tmp leak --------------------------------------------


def test_no_tmp_leak_on_success(tmp_path):
    lc.write_guardian_state("IDLE")
    leftovers = [p for p in tmp_path.iterdir() if p.name.startswith(".lc-")]
    assert leftovers == []


def test_concurrent_append_no_event_lost(tmp_path, monkeypatch):
    """Two threads calling append_transcript_event concurrently must not lose
    each other's event (flock guards the read-modify-write window)."""
    p = tmp_path / "concurrent.jsonl"
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(p))

    N = 40
    errors: list[str] = []
    barrier = threading.Barrier(2)

    def writer(label: str):
        barrier.wait()  # both threads enter append simultaneously
        for i in range(N):
            ok = lc.append_transcript_event(text=f"{label}-{i}", path=p)
            if not ok:
                errors.append(f"{label}-{i} append returned False")

    t1 = threading.Thread(target=writer, args=("A",))
    t2 = threading.Thread(target=writer, args=("B",))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors, errors
    events = lc.read_transcript_events(path=p)
    texts = {e["text"] for e in events}
    # Both writers appended N events each; the ring is trimmed to
    # MAX_TRANSCRIPT_LINES (100) which is ≥ 2×N=80 so nothing is trimmed.
    assert len(events) == 2 * N, (
        f"expected {2 * N} events, got {len(events)}; "
        f"missing: {({f'A-{i}' for i in range(N)} | {f'B-{i}' for i in range(N)}) - texts}"
    )


# --- look-at / camera -------------------------------------------------------


def test_look_at_verbs_are_known():
    assert lc.VERB_LOOK_AT in lc.KNOWN_VERBS
    assert lc.VERB_CAPTURE in lc.KNOWN_VERBS


def test_look_at_request_roundtrip():
    assert lc.consume_look_at_request() is None
    assert lc.write_look_at_request("robot tank") is True
    assert lc.consume_look_at_request() == "robot tank"
    assert lc.consume_look_at_request() is None


def test_look_at_request_rejects_empty():
    assert lc.write_look_at_request("   ") is False
    assert lc.consume_look_at_request() is None


def test_look_at_result_roundtrip():
    assert lc.read_look_at_result() is None
    assert lc.write_look_at_result({"ok": True, "reason": "centered", "query": "tank"})
    got = lc.read_look_at_result()
    assert got["ok"] is True
    assert got["reason"] == "centered"
    assert "ts" in got


def test_look_at_result_ring_keeps_earlier_query():
    """Issue #36 — a later write must not erase an earlier query's result."""
    assert lc.write_look_at_result(
        {"ok": True, "reason": "centered", "status": "done", "query": "cat"})
    assert lc.write_look_at_result(
        {"ok": False, "reason": "pending", "status": "pending", "query": "dog"})
    cat = lc.look_at_result_for("cat")
    dog = lc.look_at_result_for("dog")
    assert cat is not None and cat["reason"] == "centered"
    assert dog is not None and dog["status"] == "pending"
    assert "recent" not in cat


def test_look_at_result_for_prefers_newest_same_query():
    assert lc.write_look_at_result(
        {"ok": False, "reason": "pending", "status": "pending", "query": "cat"})
    assert lc.write_look_at_result(
        {"ok": False, "reason": "pending", "status": "pending", "query": "dog"})
    assert lc.write_look_at_result(
        {"ok": True, "reason": "centered", "status": "done", "query": "cat"})
    cat = lc.look_at_result_for("cat")
    assert cat is not None and cat["reason"] == "centered"


def test_camera_frame_age_none_when_missing():
    assert lc.read_camera_frame() is None
    assert lc.camera_frame_age_s() is None


# --- #305: cross-process merge-under-flock ---------------------------------


def _child_publish(path, state, guard):
    import reachy_subconscious_expression_app.core.live_contracts as lc

    lc.write_guardian_state(state, guard_mode_engaged=guard, path=path,
                            preserve_guard=True)


def test_cross_process_publish_preserves_engaged_guard(tmp_path):
    """A concurrent cross-process publish must not drop guard_mode_engaged (#41)."""
    import multiprocessing as mp

    path = tmp_path / "guardian.json"
    # Seed an engaged guard.
    assert lc.write_guardian_state("IDLE", guard_mode_engaged=True, path=path)
    procs = [
        mp.Process(target=_child_publish, args=(path, "LISTENING", False))
        for _ in range(4)
    ]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=10)
    data = json.loads(path.read_text())
    assert data["guard_mode_engaged"] is True, "guard was dropped by a concurrent publish"


def test_explicit_clear_guard_preserve_false(tmp_path):
    path = tmp_path / "guardian.json"
    assert lc.write_guardian_state("IDLE", guard_mode_engaged=True, path=path)
    assert lc.write_guardian_state("SLEEPING", guard_mode_engaged=False,
                                   path=path, preserve_guard=False)
    assert json.loads(path.read_text())["guard_mode_engaged"] is False
