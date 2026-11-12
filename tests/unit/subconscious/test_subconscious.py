"""Contract tests for M6 — state machine, SDK limits, motion executor."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

from reachy_subconscious_expression_app.expression.primitives import Primitive, PrimitiveRegistry
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious import motor_state
from reachy_subconscious_expression_app.subconscious.motion_executor import (
    _resolve_primitive,
    execute_desire,
)
from reachy_subconscious_expression_app.subconscious.sdk_limits import (
    BODY_HEAD_YAW_DELTA_MAX,
    HEAD_PITCH_MAX,
    HEAD_YAW_MAX,
    clamp_pose,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
    VALID_TRANSITIONS,
)


# ---- state machine -------------------------------------------------------

def test_state_machine_starts_in_initial():
    sm = StateMachine(initial=State.IDLE)
    assert sm.current == State.IDLE


def test_valid_transition_succeeds():
    sm = StateMachine(initial=State.IDLE)
    assert sm.transition(State.LISTENING, reason="vad") is True
    assert sm.current == State.LISTENING


def test_invalid_transition_rejected():
    sm = StateMachine(initial=State.SLEEPING)
    # SLEEPING -> SPEAKING is not valid (must go through IDLE)
    assert sm.transition(State.SPEAKING) is False
    assert sm.current == State.SLEEPING


def test_self_transition_is_noop_but_succeeds():
    sm = StateMachine(initial=State.IDLE)
    assert sm.transition(State.IDLE) is True
    assert sm.current == State.IDLE


def test_sleeping_only_exits_to_idle():
    """The whole point of SLEEPING is that wake-event lands you in IDLE first."""
    assert VALID_TRANSITIONS[State.SLEEPING] == {State.IDLE}


def test_history_is_recorded():
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING, reason="vad-up")
    sm.transition(State.THINKING, reason="utterance-end")
    sm.transition(State.SPEAKING, reason="llm-stream-start")
    h = sm.history(10)
    assert len(h) == 3
    assert h[-1]["to"] == "SPEAKING"
    assert h[-1]["reason"] == "llm-stream-start"


def test_listeners_called_on_transition():
    sm = StateMachine(initial=State.IDLE)
    calls = []
    sm.on_change(lambda f, t: calls.append((f, t)))
    sm.transition(State.LISTENING)
    assert calls == [(State.IDLE, State.LISTENING)]


def test_listener_exception_does_not_break_transition():
    sm = StateMachine(initial=State.IDLE)
    sm.on_change(lambda f, t: 1/0)
    assert sm.transition(State.LISTENING) is True


# ---- SDK limits ----------------------------------------------------------

def test_clamp_within_limits_is_identity():
    r = clamp_pose(body_yaw=10, head_yaw=20, head_pitch=10, head_roll=-5)
    assert r.body_yaw == 10
    assert r.head_yaw == 20
    assert r.clamped == []


def test_clamp_head_pitch_exceeds_max():
    r = clamp_pose(body_yaw=0, head_yaw=0, head_pitch=60, head_roll=0)
    assert r.head_pitch == HEAD_PITCH_MAX
    assert any("head_pitch" in e for e in r.clamped)


def test_clamp_combined_delta_pulls_head_back():
    # body_yaw=0, head_yaw=65 → delta=65 (at limit, ok)
    # body_yaw=0, head_yaw exceeding → clamp first to 65 by axis, then combined ok
    # but if body_yaw=-50, head_yaw=60 (axis-valid) → delta=110 > 65 → clamp head_yaw
    r = clamp_pose(body_yaw=-50, head_yaw=60, head_pitch=0, head_roll=0)
    assert r.head_yaw - r.body_yaw <= BODY_HEAD_YAW_DELTA_MAX + 0.001
    assert any("combined" in e for e in r.clamped)


def test_clamp_head_yaw_axis_limit():
    r = clamp_pose(body_yaw=0, head_yaw=100, head_pitch=0, head_roll=0)
    assert r.head_yaw == HEAD_YAW_MAX


# ---- motion executor -----------------------------------------------------

def _stub_registry(dances=None, emotions=None):
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, "", 3.0) for n in (dances or [])},
        emotions={n: Primitive("emotion", n, "", 2.0) for n in (emotions or [])},
    )


def test_resolve_uses_explicit_primitive_first():
    reg = _stub_registry(dances=["simple_nod"])
    d = MotionDesire(source="tool_call", intent="amused", primitives=["simple_nod"])
    name, kind = _resolve_primitive(d, reg)
    assert name == "simple_nod"
    assert kind == "dance"


def test_resolve_falls_back_to_intent_when_explicit_missing():
    reg = _stub_registry(emotions=["welcoming1"])
    d = MotionDesire(source="tool_call", intent="greet")
    name, kind = _resolve_primitive(d, reg)
    assert name == "welcoming1"
    assert kind == "emotion"


def test_resolve_skips_unknown_explicit_falls_through_to_intent():
    reg = _stub_registry(emotions=["welcoming1"])
    d = MotionDesire(source="tool_call", intent="greet",
                     primitives=["nonsense_primitive"])
    name, kind = _resolve_primitive(d, reg)
    assert name == "welcoming1"


def test_execute_desire_skips_sleep_sentinel():
    """The calm/0.0 sentinel from sleep_tool should not trigger motion."""
    reg = _stub_registry(emotions=["serenity1"])
    fake = MagicMock()
    d = MotionDesire(source="tool_call", intent="calm", intensity=0.0)
    plan = execute_desire(d, fake, reg)
    assert plan is None
    fake.play_move.assert_not_called()


def test_execute_desire_drops_when_no_primitive_available():
    reg = _stub_registry()  # empty
    fake = MagicMock()
    d = MotionDesire(source="tool_call", intent="amused", intensity=0.5)
    plan = execute_desire(d, fake, reg)
    assert plan is None
    fake.play_move.assert_not_called()


def test_execute_desire_resilient_to_play_move_failure():
    """If play_move raises, the executor swallows + logs, returns None."""
    reg = _stub_registry(emotions=["welcoming1"])
    fake = MagicMock()
    fake.play_move.side_effect = RuntimeError("motor offline")
    # We need build_move not to fail; force the primitives path via mocking.
    # Simpler: just verify the *call* into the executor doesn't propagate.
    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    # build_move will try to load RecordedMoves which may or may not be available;
    # if it does, fake.play_move raises and execute_desire returns None;
    # if it doesn't, _resolve gets None and we also return None. Either way:
    plan = execute_desire(d, fake, reg)
    assert plan is None


# ---- M12 START_ASLEEP flag -----------------------------------------------


def test_start_asleep_env_var_parsing(monkeypatch):
    """Standard truthy/falsy parsing for the M12 start-asleep flag."""
    import importlib
    import reachy_subconscious_expression_app.subconscious.service as svc_mod

    for truthy in ("1", "true", "yes", "on", "TRUE"):
        monkeypatch.setenv("REACHY_START_ASLEEP", truthy)
        importlib.reload(svc_mod)
        assert svc_mod.START_ASLEEP is True, f"value {truthy!r} should be truthy"

    for falsy in ("0", "false", "no", "off", "", "anything-else"):
        monkeypatch.setenv("REACHY_START_ASLEEP", falsy)
        importlib.reload(svc_mod)
        assert svc_mod.START_ASLEEP is False, f"value {falsy!r} should be falsy"

    monkeypatch.delenv("REACHY_START_ASLEEP", raising=False)
    importlib.reload(svc_mod)
    assert svc_mod.START_ASLEEP is False  # default off


# ---- M36 motor-state contract --------------------------------------------


def test_motor_state_round_trip(tmp_path):
    """Write then read should round-trip the schema fields."""
    p = tmp_path / "state.json"
    ok = motor_state.write_primitive_start(
        "welcoming1", kind="emotion", duration_s=2.5, queue_depth=4, path=p,
    )
    assert ok is True
    got = motor_state.read_state(p)
    assert got is not None
    assert got["current_primitive"] == "welcoming1"
    assert got["kind"] == "emotion"
    assert got["duration_s"] == 2.5
    assert got["queue_depth"] == 4
    assert got["motors_at_rest"] is False
    assert got["started_at"] is not None


def test_motor_state_read_missing_returns_none(tmp_path):
    assert motor_state.read_state(tmp_path / "nope.json") is None


def test_motor_state_read_corrupt_returns_none(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{this is not, json")
    assert motor_state.read_state(p) is None


def test_motor_state_completion_increments_counter(tmp_path, monkeypatch):
    p = tmp_path / "state.json"
    # Reset the in-process counter so this test is order-independent.
    monkeypatch.setattr(motor_state, "_runtime_counter", {"n": -1})
    motor_state.write_primitive_done(path=p)
    s1 = motor_state.read_state(p)
    motor_state.write_primitive_done(path=p)
    s2 = motor_state.read_state(p)
    assert s2["completed_count"] == s1["completed_count"] + 1


def test_motor_state_atomic_write_no_partial_files(tmp_path):
    """After a successful write the directory holds exactly the final file."""
    p = tmp_path / "state.json"
    motor_state.write_motor_wake(queue_depth=0, path=p)
    files = [f.name for f in tmp_path.iterdir()]
    assert "state.json" in files
    # No leftover temp file from the atomic write.
    assert not any(f.startswith(".motor-state.") for f in files)


def test_execute_desire_writes_state_transitions(tmp_path, monkeypatch):
    """End-to-end: a successful execute_desire writes wake → start → done."""
    p = tmp_path / "state.json"
    # Reset counter so we can assert specific values.
    monkeypatch.setattr(motor_state, "_runtime_counter", {"n": -1})

    reg = _stub_registry(emotions=["welcoming1"])
    fake_reachy = MagicMock()

    captured_writes: list[dict] = []
    real_write = motor_state.write_state

    def _capture(payload, path=None):
        captured_writes.append(dict(payload))
        return real_write(payload, path=p)  # always redirect to our tmp file

    monkeypatch.setattr(motor_state, "write_state", _capture)

    # Bypass build_move (avoids requiring the real RecordedMoves dep).
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: object(),
    )

    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    wake = MagicMock()
    plan = execute_desire(
        d, fake_reachy, reg,
        wake_motors_fn=wake,
        motors_at_rest=True,
        queue_depth=2,
        motor_state_path=p,
    )
    assert plan is not None
    wake.assert_called_once()
    fake_reachy.play_move.assert_called_once()

    # We expect at least three motor_state writes in order:
    # motor_wake (motors_at_rest=False, no current), then primitive_start
    # (current_primitive set), then primitive_done (current_primitive None).
    primitives = [w.get("current_primitive") for w in captured_writes]
    assert None in primitives  # wake + done
    assert "welcoming1" in primitives  # start

    # Final on-disk state: idle (post-done).
    final = motor_state.read_state(p)
    assert final is not None
    assert final["current_primitive"] is None
    assert final["completed_count"] >= 1
    assert final["queue_depth"] == 2


def test_execute_desire_clears_state_on_play_move_failure(tmp_path, monkeypatch):
    """When play_move raises, the executor still writes a 'done' to clear the UI."""
    p = tmp_path / "state.json"
    monkeypatch.setattr(motor_state, "_runtime_counter", {"n": -1})

    reg = _stub_registry(emotions=["welcoming1"])
    fake_reachy = MagicMock()
    fake_reachy.play_move.side_effect = RuntimeError("motor offline")
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: object(),
    )

    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    plan = execute_desire(
        d, fake_reachy, reg,
        motors_at_rest=False,
        queue_depth=0,
        motor_state_path=p,
    )
    assert plan is None  # failure path
    final = motor_state.read_state(p)
    # Even on failure, the UI should not be stuck showing a "playing" primitive.
    assert final is not None
    assert final["current_primitive"] is None


def test_execute_desire_safe_write_swallows_io_errors(monkeypatch):
    """If motor_state writers raise, execute_desire still returns normally."""
    reg = _stub_registry(emotions=["welcoming1"])
    fake_reachy = MagicMock()

    def _boom(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(motor_state, "write_motor_wake", _boom)
    monkeypatch.setattr(motor_state, "write_primitive_start", _boom)
    monkeypatch.setattr(motor_state, "write_primitive_done", _boom)
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.subconscious.motion_executor.build_move",
        lambda name, kind: object(),
    )

    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    plan = execute_desire(d, fake_reachy, reg, motors_at_rest=False, queue_depth=0)
    # Even with all writes failing, motion executed and we got a plan back.
    assert plan is not None
    fake_reachy.play_move.assert_called_once()


# ---- M77: daemon-readiness gate ------------------------------------------

from reachy_subconscious_expression_app.subconscious import service as _svc


def _make_service():
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )
    return SubconsciousService(
        queue=MagicMock(), state_machine=StateMachine(initial=State.IDLE)
    )


def test_wait_for_daemon_returns_true_when_port_open(monkeypatch):
    monkeypatch.setattr("socket.create_connection",
                        lambda *a, **k: MagicMock())  # context-manager-ish
    svc = _make_service()
    assert svc._wait_for_daemon() is True


def test_wait_for_daemon_retries_then_succeeds(monkeypatch):
    """Cold-boot race: port refuses a couple of times, then comes up. The gate
    must keep probing and return True, not crash on the first refusal."""
    monkeypatch.setattr(_svc, "DAEMON_WAIT_INITIAL_DELAY_S", 0.01)
    monkeypatch.setattr(_svc, "DAEMON_WAIT_MAX_DELAY_S", 0.01)
    monkeypatch.setattr(_svc, "DAEMON_WAIT_TIMEOUT_S", 5.0)
    calls = {"n": 0}

    def _flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ConnectionRefusedError(111, "refused")
        return MagicMock()

    monkeypatch.setattr("socket.create_connection", _flaky)
    svc = _make_service()
    assert svc._wait_for_daemon() is True
    assert calls["n"] == 3


def test_wait_for_daemon_returns_false_on_timeout(monkeypatch):
    """Daemon never comes up: must give up at the deadline (NOT hang) and
    return False so run() still attempts the connect + crashes/respawns
    normally rather than blocking forever."""
    monkeypatch.setattr(_svc, "DAEMON_WAIT_INITIAL_DELAY_S", 0.01)
    monkeypatch.setattr(_svc, "DAEMON_WAIT_MAX_DELAY_S", 0.01)
    monkeypatch.setattr(_svc, "DAEMON_WAIT_TIMEOUT_S", 0.05)

    def _always_refuse(*a, **k):
        raise ConnectionRefusedError(111, "refused")

    monkeypatch.setattr("socket.create_connection", _always_refuse)
    svc = _make_service()
    assert svc._wait_for_daemon() is False


def test_wait_for_daemon_aborts_on_stop(monkeypatch):
    """If stop() is signalled while waiting, the gate returns promptly."""
    monkeypatch.setattr(_svc, "DAEMON_WAIT_INITIAL_DELAY_S", 0.01)
    monkeypatch.setattr(_svc, "DAEMON_WAIT_TIMEOUT_S", 60.0)

    def _always_refuse(*a, **k):
        raise ConnectionRefusedError(111, "refused")

    monkeypatch.setattr("socket.create_connection", _always_refuse)
    svc = _make_service()
    svc._stop.set()  # already asked to stop
    assert svc._wait_for_daemon() is False


# ---- M77.1: media-released self-heal (ensure_media_acquired) -------------
#
# The folded app crash-looped 4,324 times on 2026-06-05 because the daemon was
# left media_released → ReachyMini() auto-selected WEBRTC → ConnectionRefused at
# construction. ensure_media_acquired() POSTs /api/media/acquire before connect.
# These mock the daemon HTTP at the urllib layer so the real helper logic runs.

class _FakeHTTPResp:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_urlopen(*, status_body=None, status_exc=None, acquire_exc=None,
                  calls=None):
    """Build a fake HTTP open(). First arg is a str URL (GET /status) or a
    Request (POST /acquire); record each (method, url) into ``calls``."""
    import json as _json

    def _open(req, timeout=None):
        is_request = hasattr(req, "full_url")
        url = req.full_url if is_request else req
        method = req.get_method() if is_request else "GET"
        if calls is not None:
            calls.append((method, url))
        if url.endswith("/status"):
            if status_exc is not None:
                raise status_exc
            return _FakeHTTPResp(_json.dumps(status_body or {}).encode())
        if url.endswith("/acquire"):
            if acquire_exc is not None:
                raise acquire_exc
            return _FakeHTTPResp(b'{"status": "ok"}')
        raise AssertionError(f"unexpected daemon URL: {url}")

    return _open


def _install_media_http(monkeypatch, **kw):
    opener = type("O", (), {"open": staticmethod(_fake_urlopen(**kw))})()
    monkeypatch.setattr(_svc, "_http_opener", lambda: opener)
    _svc.reset_media_hold()


def test_ensure_media_acquired_posts_when_released(monkeypatch):
    """Released daemon: must POST /api/media/acquire (status checked first)."""
    calls = []
    _install_media_http(
        monkeypatch,
        status_body={"available": False, "released": True, "no_media": False},
        calls=calls)
    _svc.ensure_media_acquired(timeout=0.1)
    # status checked first (GET), then acquire POSTed.
    assert calls[0][0] == "GET" and calls[0][1].endswith("/api/media/status")
    assert any(m == "POST" and u.endswith("/api/media/acquire")
               for m, u in calls)


def test_ensure_media_acquired_skips_when_held(monkeypatch):
    """Healthy daemon (media held): must NOT POST acquire — no needless write."""
    calls = []
    _install_media_http(
        monkeypatch,
        status_body={"available": True, "released": False, "no_media": False},
        calls=calls)
    _svc.ensure_media_acquired(timeout=0.1)
    assert all(not url.endswith("/acquire") for _, url in calls)


def test_ensure_media_acquired_acquires_defensively_when_status_unreadable(
        monkeypatch):
    """Status GET fails → can't tell if released → acquire anyway (idempotent),
    never guess that it's fine."""
    calls = []
    _install_media_http(
        monkeypatch, status_exc=OSError("status boom"), calls=calls)
    _svc.ensure_media_acquired(timeout=0.1)
    assert any(m == "POST" and u.endswith("/api/media/acquire")
               for m, u in calls)


def test_ensure_media_acquired_swallows_acquire_failure(monkeypatch):
    """Acquire POST failing is logged but must NOT raise — boot must proceed."""
    _install_media_http(
        monkeypatch,
        status_body={"released": True}, acquire_exc=OSError("refused"))
    _svc.ensure_media_acquired(timeout=0.1)  # must not raise


# ---- M62: connection injection (shared-owner mode) -----------------------


def _neutralise_run_deps(monkeypatch):
    """Stub the heavy, motor/IO-touching parts of run() so it can be driven in a
    test with a pre-set _stop (loop body skipped) without spawning real
    controller threads or reading state files. The connection-ownership branch
    under test is untouched."""
    monkeypatch.setattr(_svc, "MotorWatchdog", MagicMock())
    monkeypatch.setattr(_svc, "spawn_default_controller", MagicMock())
    monkeypatch.setattr(_svc.power_mod, "PowerController", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "AntennaListener", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "gate_reachy", MagicMock())
    monkeypatch.setattr(_svc.antenna_mod, "release_antennas", MagicMock())


def test_run_self_owned_takes_lock_and_opens_handle(monkeypatch):
    """Standalone (reachy=None): run() must gate on daemon readiness, take the
    file motor_lock, and open its OWN ReachyMini — unchanged from before M62."""
    _neutralise_run_deps(monkeypatch)
    lock_spy = MagicMock()
    reachy_cls = MagicMock()
    wait_calls = {"n": 0}
    monkeypatch.setattr(_svc, "motor_lock", lock_spy)
    monkeypatch.setattr("reachy_mini.ReachyMini", reachy_cls)
    monkeypatch.setattr(
        _svc.SubconsciousService, "_wait_for_daemon",
        lambda self: wait_calls.__setitem__("n", wait_calls["n"] + 1) or True,
    )

    svc = _make_service()
    svc._stop.set()  # exit the drain loop immediately
    rc = svc.run()

    assert rc == 0
    lock_spy.assert_called_once_with(name="subconscious-body")
    reachy_cls.assert_called_once()
    assert wait_calls["n"] == 1


def test_run_injected_skips_lock_and_uses_shared_handle(monkeypatch):
    """M62 shared-owner mode: an injected ReachyMini must be used directly with
    NO file motor_lock, NO new ReachyMini(), and NO daemon-readiness wait (the
    shell already connected). Single motor owner = the shell's one handle."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    _neutralise_run_deps(monkeypatch)
    lock_spy = MagicMock()
    reachy_cls = MagicMock()
    wait_calls = {"n": 0}
    monkeypatch.setattr(_svc, "motor_lock", lock_spy)
    monkeypatch.setattr("reachy_mini.ReachyMini", reachy_cls)
    monkeypatch.setattr(
        _svc.SubconsciousService, "_wait_for_daemon",
        lambda self: wait_calls.__setitem__("n", wait_calls["n"] + 1) or True,
    )

    injected = MagicMock(name="injected_reachy")
    svc = SubconsciousService(
        queue=MagicMock(),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=injected,
    )
    svc._stop.set()
    rc = svc.run()

    assert rc == 0
    assert svc._reachy is injected
    lock_spy.assert_not_called()
    reachy_cls.assert_not_called()
    assert wait_calls["n"] == 0
    injected.enable_motors.assert_called()
    assert injected.goto_target.called or injected.wake_up.called


# ---- M86.1 — ambient-motion suppression during a guard patrol -------------
def test_suppress_ambient_fn_defaults_to_false():
    """No predicate injected => antenna-idle is NEVER suppressed (byte-for-byte
    unchanged behaviour outside guard mode)."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    svc = SubconsciousService()
    assert svc._suppress_ambient_fn() is False


def test_suppress_ambient_fn_is_read_live_each_call():
    """The guardian injects ``lambda: self._guard_suppress_ambient``; the
    subconscious must read it fresh each tick so toggling guard mode takes
    effect immediately (not latched at construction)."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    flag = {"on": False}
    svc = SubconsciousService(suppress_ambient_fn=lambda: flag["on"])
    assert svc._suppress_ambient_fn() is False
    flag["on"] = True
    assert svc._suppress_ambient_fn() is True


# ---- M86.2 — motor-pause: NO subconscious motor writes during a guard patrol


def test_motor_paused_fn_defaults_to_false():
    """No predicate injected => the subconscious is NEVER motor-paused, so its
    motor seams behave byte-for-byte as before outside guard mode."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    svc = SubconsciousService()
    assert svc._motor_paused_fn() is False


def test_motor_paused_fn_is_read_live_each_call():
    """The guardian injects ``lambda: self._guard_motor_paused``; the
    subconscious must read it fresh each tick so toggling guard takes effect
    immediately (and a respawn-mid-guard comes up paused)."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    flag = {"on": False}
    svc = SubconsciousService(motor_paused_fn=lambda: flag["on"])
    assert svc._motor_paused_fn() is False
    flag["on"] = True
    assert svc._motor_paused_fn() is True


def test_run_comes_up_motor_paused_skips_energize(monkeypatch):
    """M86.2 — when (re)spawned WHILE guard owns the motors, run() must NOT
    energize + wake_up (those are motor WRITES that fought the patrol live).
    The patrol thread already energised the motors and is the sole driver."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    _neutralise_run_deps(monkeypatch)

    injected = MagicMock(name="injected_reachy")
    svc = SubconsciousService(
        queue=MagicMock(),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=injected,
        motor_paused_fn=lambda: True,  # guard engaged at spawn time
    )
    svc._stop.set()  # exit the drain loop immediately
    rc = svc.run()

    assert rc == 0
    # The whole point: NO energize / NO wake-up motion while paused.
    injected.enable_motors.assert_not_called()
    injected.wake_up.assert_not_called()
    # And nothing here disengaged motors either (goto_sleep is the patrol's
    # business, not ours) — we simply leave them to the patrol thread.
    injected.goto_sleep.assert_not_called()


def test_run_not_paused_energizes_normally(monkeypatch):
    """Guard OFF (predicate False): run() energizes + wakes up exactly as
    before — byte-for-byte default."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    _neutralise_run_deps(monkeypatch)

    injected = MagicMock(name="injected_reachy")
    svc = SubconsciousService(
        queue=MagicMock(),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=injected,
        motor_paused_fn=lambda: False,
    )
    svc._stop.set()
    rc = svc.run()

    assert rc == 0
    injected.enable_motors.assert_called()
    assert injected.goto_target.called or injected.wake_up.called


def test_run_survives_watchdog_start_failure(monkeypatch):
    """Regression: watchdog.start() can raise RuntimeError under thread
    exhaustion; it ran BEFORE the loop's try/finally + disengage, so an
    unguarded raise crashed run() (rc=2) and left the energised motors WITHOUT a
    goto_sleep/disable. The service must instead degrade to no watchdog and shut
    down cleanly, disengaging the motors it energised."""
    from reachy_subconscious_expression_app.subconscious import service as _svc
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    _neutralise_run_deps(monkeypatch)
    bad_wd = MagicMock()
    bad_wd.start.side_effect = RuntimeError("can't start new thread")
    monkeypatch.setattr(_svc, "MotorWatchdog", MagicMock(return_value=bad_wd))

    injected = MagicMock(name="injected_reachy")
    svc = SubconsciousService(
        queue=MagicMock(),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=injected,
        motor_paused_fn=lambda: False,
    )
    svc._stop.set()
    rc = svc.run()

    assert rc == 0                          # degraded, not crashed (was 2)
    injected.enable_motors.assert_called()  # it energized
    injected.goto_sleep.assert_called()     # ...and disengaged on shutdown
    injected.disable_motors.assert_called()


def test_run_shutdown_does_not_disengage_while_paused(monkeypatch):
    """M86.2 belt-and-braces: if the subconscious is stopped while STILL
    motor-paused (guard somehow still engaged at teardown), the final-shutdown
    goto_sleep/disable_motors must NOT fire — the patrol owns the motors. We
    use a predicate that reads False at connect (so it energizes, motors awake)
    then True at shutdown, reproducing the awake+paused race the guard defends."""
    from reachy_subconscious_expression_app.subconscious.service import (
        SubconsciousService,
    )

    _neutralise_run_deps(monkeypatch)

    # Predicate flips: connect sees False (energize), shutdown sees True.
    calls = {"n": 0}

    def _paused():
        calls["n"] += 1
        # First read is the connect-time energize gate; flip True afterwards so
        # the loop + shutdown observe "paused".
        return calls["n"] > 1

    injected = MagicMock(name="injected_reachy")
    svc = SubconsciousService(
        queue=MagicMock(),
        state_machine=StateMachine(initial=State.IDLE),
        reachy=injected,
        motor_paused_fn=_paused,
    )
    svc._stop.set()
    rc = svc.run()

    assert rc == 0
    # Energized at connect (first predicate read was False).
    injected.enable_motors.assert_called()
    assert injected.goto_target.called or injected.wake_up.called
    # But shutdown saw paused=True → must NOT disengage (no fight with patrol).
    injected.goto_sleep.assert_not_called()
    injected.disable_motors.assert_not_called()


def test_run_rereads_motor_pause_per_desire(monkeypatch):
    """M24/bug2 — the guard motor-pause is re-read PER DESIRE, not once per
    drained batch. A single drain can hold the motors for tens of seconds (each
    play_move blocks ~2-6s); if a guard ENTER lands mid-batch, every REMAINING
    desire must immediately execute TTS-only so the subconscious stops driving
    motors while the patrol thread takes over. Read-once-per-batch (the old bug)
    would keep moving for the rest of the batch — two concurrent motor writers."""
    _neutralise_run_deps(monkeypatch)
    # Keep the loop body hermetic: no real notification-file reads this tick.
    monkeypatch.setattr(_svc, "drain_notifications_to_desires", lambda **k: None)

    calls: list[bool] = []
    paused = {"on": False}
    q = MagicMock()
    q.drain.side_effect = [["d1", "d2", "d3"]]  # one batch, processed in full

    svc = _svc.SubconsciousService(
        queue=q,
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        motor_paused_fn=lambda: paused["on"],
    )

    def _fake_execute(d, reachy, registry, *, tts_only, **kw):
        calls.append(tts_only)
        if len(calls) == 1:
            paused["on"] = True       # guard ENGAGES right after the 1st desire
        if len(calls) >= 3:
            svc._stop.set()           # bound the outer loop once the batch is done

    monkeypatch.setattr(_svc, "execute_desire", _fake_execute)

    rc = svc.run()

    assert rc == 0
    # Old read-once-per-batch code records [False, False, False]; per-desire
    # re-read makes the takeover land on desires 2 and 3.
    assert calls == [False, True, True]


def test_run_flags_motor_busy_around_real_motor_write(monkeypatch):
    """M24/bug1 — the subconscious SETs the guardian's motor-busy Event around a
    desire that ACTUALLY drives motors (tts_only=False) so the guard patrol's
    ENTER barrier can wait for the in-flight play_move to finish, and it leaves
    the flag CLEAR for a tts_only desire (which touches no motors). We record the
    flag state observed INSIDE execute_desire."""
    import threading

    _neutralise_run_deps(monkeypatch)
    monkeypatch.setattr(_svc, "drain_notifications_to_desires", lambda **k: None)

    busy = threading.Event()
    observed: list[bool] = []
    # Desire 1 drives motors (paused False); desire 2 is paused (tts_only True).
    paused_seq = {"vals": [False, True]}
    q = MagicMock()
    q.drain.side_effect = [["d1", "d2"]]

    svc = _svc.SubconsciousService(
        queue=q,
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        motor_paused_fn=lambda: paused_seq["vals"][min(len(observed),
                                                       len(paused_seq["vals"]) - 1)],
        motor_busy_event=busy,
    )

    def _fake_execute(d, reachy, registry, *, tts_only, **kw):
        # The flag must be SET iff this desire actually drives motors.
        observed.append(busy.is_set())
        if len(observed) >= 2:
            svc._stop.set()

    monkeypatch.setattr(_svc, "execute_desire", _fake_execute)

    rc = svc.run()

    assert rc == 0
    # Desire 1 (motor write): flag SET during the call. Desire 2 (tts_only):
    # flag left CLEAR (no motors touched).
    assert observed == [True, False]
    # And after the whole batch the flag is CLEAR again (finally ran).
    assert busy.is_set() is False


def test_run_clears_motor_busy_even_when_execute_raises(monkeypatch):
    """M24/bug1 — the motor-busy Event MUST be cleared in a finally: if a motor
    write (execute_desire) raises mid-flight, the patrol's ENTER barrier must not
    be left blocked forever on a stuck busy flag."""
    import threading

    _neutralise_run_deps(monkeypatch)
    monkeypatch.setattr(_svc, "drain_notifications_to_desires", lambda **k: None)

    busy = threading.Event()
    q = MagicMock()
    q.drain.side_effect = [["d1"]]

    svc = _svc.SubconsciousService(
        queue=q,
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        motor_paused_fn=lambda: False,   # a real motor write -> flag is set
        motor_busy_event=busy,
    )

    def _boom(d, reachy, registry, *, tts_only, **kw):
        # Flag was set just before this call; raising must still clear it.
        assert busy.is_set() is True
        svc._stop.set()
        raise RuntimeError("Motor communication error!")

    monkeypatch.setattr(_svc, "execute_desire", _boom)

    rc = svc.run()

    assert rc == 0
    assert busy.is_set() is False, (
        "a raising motor write left the patrol's ENTER barrier stuck busy")


def test_run_downgrades_to_tts_only_when_guard_engages_in_read_set_gap(monkeypatch):
    """Wave-2 QA fix: the bug1 ENTER-handshake read->set TOCTOU. If guard engages
    between the per-desire pause read and the motor-busy Event SET, the desire is
    DOWNGRADED to tts_only (busy left clear) so the subconscious never drives
    motors the patrol's ENTER barrier did not see it claim."""
    import threading

    _neutralise_run_deps(monkeypatch)
    monkeypatch.setattr(_svc, "drain_notifications_to_desires", lambda **k: None)

    busy = threading.Event()
    calls = []
    q = MagicMock()
    q.drain.side_effect = [["d1"]]

    svc = _svc.SubconsciousService(
        queue=q,
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        # Pause flips exactly at the read->set boundary: clear until the
        # subconscious SETS busy (== guard engaging in that gap), True on re-read.
        motor_paused_fn=lambda: busy.is_set(),
        motor_busy_event=busy,
    )

    def _fake_execute(d, reachy, registry, *, tts_only, **kw):
        calls.append(tts_only)
        svc._stop.set()

    monkeypatch.setattr(_svc, "execute_desire", _fake_execute)

    rc = svc.run()

    assert rc == 0
    assert calls == [True], "guard engaged in the read->set gap -> desire must run tts_only"
    assert busy.is_set() is False, "busy must be released, not left blocking the patrol"


def test_desire_has_held_motion_for_express_fire():
    """Puppet Fire / named primitives are held; hermetic string tokens are not."""
    from reachy_subconscious_expression_app.subconscious.service import (
        desire_has_held_motion,
        motion_only_copy,
    )
    d = MotionDesire(source="tool_call", intent="acknowledge", primitives=["happy"])
    assert desire_has_held_motion(d) is True
    assert desire_has_held_motion("d1") is False
    quiet = MotionDesire(source="ambient", intent="calm", intensity=0.0)
    assert desire_has_held_motion(quiet) is False
    stripped = motion_only_copy(d)
    assert stripped.announce_text is None
    assert stripped.primitives == ["happy"]


def test_run_holds_express_motion_until_guard_releases(monkeypatch):
    """Fire during Guard speaks (tts_only) then plays the move after pause lifts."""
    _neutralise_run_deps(monkeypatch)
    monkeypatch.setattr(_svc, "drain_notifications_to_desires", lambda **k: None)

    desire = MotionDesire(source="tool_call", intent="acknowledge", primitives=["happy"])
    paused = {"on": True}
    q = MagicMock()
    q.drain.side_effect = lambda: [desire] if paused["on"] else []

    svc = _svc.SubconsciousService(
        queue=q,
        state_machine=StateMachine(initial=State.IDLE),
        reachy=MagicMock(),
        motor_paused_fn=lambda: paused["on"],
    )

    calls: list[bool] = []

    def _fake_execute(d, reachy, registry, *, tts_only, **kw):
        calls.append(tts_only)
        if len(calls) == 1:
            paused["on"] = False
        if len(calls) >= 2:
            svc._stop.set()

    monkeypatch.setattr(_svc, "execute_desire", _fake_execute)

    rc = svc.run()

    assert rc == 0
    assert calls == [True, False]
    assert svc._held_motion_desires == []
