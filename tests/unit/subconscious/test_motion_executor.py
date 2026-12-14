"""Contract tests for M55.2 + M55.3 — wake-cache hit + notif synth-first.

The pre-existing motion-executor tests live in ``tests/test_subconscious.py``
(historical layout). This file specifically exercises the announce_text /
TTS path: the cache short-circuit (M55.2) and the notification-source
sequential ordering (M55.3).
"""

from __future__ import annotations

import sys
import threading
import time
from types import ModuleType
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.expression.primitives import Primitive, PrimitiveRegistry
from reachy_subconscious_expression_app.core.schema import MotionDesire, MotionDesireContext
from reachy_subconscious_expression_app.subconscious import motion_executor
from reachy_subconscious_expression_app.subconscious.motion_executor import (
    _desire_is_notification,
    _is_notification_source,
    _notif_tts_first_enabled,
    execute_desire,
)
from reachy_subconscious_expression_app.tts import wake_cache as wc


# --- helpers --------------------------------------------------------------


def _stub_registry(emotions=("welcoming1",), dances=()):
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, "", 3.0) for n in dances},
        emotions={n: Primitive("emotion", n, "", 2.0) for n in emotions},
    )


@pytest.fixture
def fake_reachy():
    return MagicMock()


@pytest.fixture
def announcement_gate(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.tts import gate

    gate_file = tmp_path / "tts-enabled"
    gate_file.write_text("on")
    monkeypatch.setattr(gate, "ENABLED_FILE", gate_file)


@pytest.fixture
def neutral_head_sdk(monkeypatch):
    import numpy as np

    utils = ModuleType("reachy_mini.utils")
    utils.create_head_pose = MagicMock(return_value=np.eye(4))
    monkeypatch.setitem(sys.modules, "reachy_mini.utils", utils)
    return utils.create_head_pose


@pytest.fixture(autouse=True)
def _bypass_build_move(monkeypatch):
    """Avoid loading the real RecordedMoves library in tests."""
    monkeypatch.setattr(
        motion_executor, "build_move", lambda name, kind: object(),
    )


@pytest.fixture(autouse=True)
def _disable_aplay_subprocess(monkeypatch):
    """Stub subprocess so no real aplay is spawned during these tests.

    Returns a list that records the WAV paths each Popen/run would have
    played; the wav-path slot in arg[0] is at index 4 for our ``aplay -q
    -D <sink> <wav>`` invocations.
    """
    played: list[str] = []

    class _FakePopen:
        def __init__(self, args, **kw):
            played.append(("popen", args))
            self._done = False
        def poll(self):
            # Pretend playback finished immediately so the multi-stage
            # close-out loop doesn't spin.
            return 0
        def wait(self, timeout=None):
            return 0
        def kill(self):
            self._done = True

    def fake_run(args, **kw):
        played.append(("run", args))
        return MagicMock(returncode=0, stderr="", stdout="")

    monkeypatch.setattr(motion_executor.subprocess, "Popen", _FakePopen)
    monkeypatch.setattr(motion_executor.subprocess, "run", fake_run)
    return played


@pytest.fixture(autouse=True)
def _isolated_wake_cache(tmp_path, monkeypatch):
    """Same isolation as test_wake_cache: redirect cache dir + drop dict."""
    monkeypatch.setattr(wc, "CACHE_DIR", tmp_path / "wake-mx")
    wc._WAKE_GREETING_CACHE.clear()
    yield
    wc._WAKE_GREETING_CACHE.clear()


# ============================================================================
# M55.3 — notification-source detection helpers
# ============================================================================


@pytest.mark.parametrize("source,expected", [
    ("ha:smoke", True),
    ("HA:Smoke", True),                # case-insensitive
    ("agent:hermes", True),
    ("mcp:bridge", True),
    ("rss:tech", True),
    ("weather:rain", True),
    ("system:boot", True),
    ("remote:dashboard", True),
    ("hermes:queue", True),
    ("reaction", False),               # internal source
    ("tool_call", False),
    ("ambient", False),
    ("", False),
    (None, False),
])
def test_is_notification_source(source, expected):
    assert _is_notification_source(source) is expected


def test_desire_is_notification_via_context_tool_call_id():
    """Production path: notifications.py stamps tool_call_id='notify:<src>'."""
    d = MotionDesire(
        source="reaction", intent="alert",
        context=MotionDesireContext(tool_call_id="notify:ha:smoke"),
    )
    assert _desire_is_notification(d) is True


def test_desire_is_notification_false_for_chat_reply():
    """A regular tool_call desire with no notify-tagged context is NOT a notif."""
    d = MotionDesire(
        source="tool_call", intent="answer",
        context=MotionDesireContext(tool_call_id="chat-turn-123"),
    )
    assert _desire_is_notification(d) is False


def test_desire_is_notification_false_for_bare_reaction():
    """Wake-greeting style desire (no context) is NOT a notification."""
    d = MotionDesire(source="reaction", intent="greet", announce_text="Yes?")
    assert _desire_is_notification(d) is False


# ============================================================================
# M55.3 — env opt-out toggle
# ============================================================================


def test_notif_tts_first_enabled_default_on(monkeypatch):
    monkeypatch.delenv("REACHY_NOTIF_TTS_FIRST", raising=False)
    assert _notif_tts_first_enabled() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off", "FALSE"])
def test_notif_tts_first_disabled_by_env(monkeypatch, val):
    monkeypatch.setenv("REACHY_NOTIF_TTS_FIRST", val)
    assert _notif_tts_first_enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "on", "TRUE"])
def test_notif_tts_first_enabled_truthy(monkeypatch, val):
    monkeypatch.setenv("REACHY_NOTIF_TTS_FIRST", val)
    assert _notif_tts_first_enabled() is True


# ============================================================================
# M55.2 — cache hit path
# ============================================================================


def _seed_cache(text: str, voice: str, payload: bytes = b"CACHED-WAV"):
    """Insert one cache entry (memory + disk) for the test."""
    wc.CACHE_DIR.mkdir(parents=True, exist_ok=True)
    p = wc.cache_path(text, voice)
    p.write_bytes(payload)
    wc._WAKE_GREETING_CACHE[(text, voice)] = payload
    return p


def test_cache_hit_skips_synth(monkeypatch, fake_reachy):
    """A desire whose announce_text matches a cached phrase + voice should
    NOT invoke the piper engine's synthesize_to_wav."""
    reg = _stub_registry(emotions=("welcoming1",))
    voice = "en_US-lessac-low"

    # Seed the cache so the executor sees a hit on lookup.
    _cached_path = _seed_cache("Yes?", voice)

    # Force the executor's persona lookup to return our test voice + use
    # piper as the engine (cache only applies to piper).
    monkeypatch.setattr(motion_executor, "_persona_voice_or_none", lambda: voice)

    synth_calls: list[str] = []

    class _SpyEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append(text)
            return Path("/never/written.wav")

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", _SpyEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.4,
        announce_text="Yes?", announce_engine="piper",
    )
    plan = execute_desire(d, fake_reachy, reg)
    assert plan is not None
    fake_reachy.play_move.assert_called_once()
    # The whole point: cache hit means NO synth call.
    assert synth_calls == [], f"expected zero synth calls, got {synth_calls!r}"


def test_cache_miss_when_voice_does_not_match(monkeypatch, fake_reachy, tmp_path, announcement_gate):
    """Cached for voice A, persona voice is B → cache miss, synth runs."""
    reg = _stub_registry(emotions=("welcoming1",))
    _seed_cache("Yes?", "en_US-lessac-low")
    # Persona swapped to a different voice mid-flight.
    monkeypatch.setattr(motion_executor, "_persona_voice_or_none",
                        lambda: "en_GB-alan-low")
    import reachy_subconscious_expression_app.identity.personas as personas_mod
    monkeypatch.setattr(personas_mod, "current_persona",
                        lambda: MagicMock(voice="en_GB-alan-low"))

    synth_calls: list[tuple[str, str | None]] = []
    real_wav = tmp_path / "real.wav"
    real_wav.write_bytes(b"WAV")

    class _SpyEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append((text, voice))
            return real_wav

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", _SpyEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.4,
        announce_text="Yes?", announce_engine="piper",
    )
    execute_desire(d, fake_reachy, reg)
    # Voice mismatch → cache MUST be bypassed → synth WAS called once.
    assert len(synth_calls) == 1, f"expected one synth call, got {synth_calls!r}"


def test_cache_hit_for_network_engine(monkeypatch, fake_reachy):
    """Issue #149: wake greetings cached under the pinned network voice
    should skip a second synth the same way piper cache hits do."""
    reg = _stub_registry(emotions=("welcoming1",))
    voice = "alloy"
    _seed_cache("Yes?", voice)
    monkeypatch.setattr(motion_executor, "_persona_voice_or_none", lambda: voice)
    monkeypatch.setattr(motion_executor, "_tts_master_on", lambda: True)

    synth_calls: list[str] = []

    class _SpyEngine:
        engine_id = "network"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append(text)
            return Path("/never/written.wav")

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("network", _SpyEngine()),
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.resolve_announce_voice",
        lambda **k: voice,
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.4,
        announce_text="Yes?", announce_engine="network", announce_voice=voice,
    )
    execute_desire(d, fake_reachy, reg)
    assert synth_calls == [], f"expected network cache hit, got {synth_calls!r}"


def test_cache_miss_for_non_piper_engine(monkeypatch, fake_reachy, tmp_path):
    """espeak waveforms are not interchangeable with the greeting cache."""
    reg = _stub_registry(emotions=("welcoming1",))
    voice = "en_US-lessac-low"
    _seed_cache("Yes?", voice)  # cached, but irrelevant for espeak.
    monkeypatch.setattr(motion_executor, "_persona_voice_or_none", lambda: voice)
    monkeypatch.setattr(motion_executor, "_tts_master_on", lambda: True)

    synth_calls: list[str] = []
    real_wav = tmp_path / "espeak.wav"
    real_wav.write_bytes(b"WAV")

    class _SpyEngine:
        engine_id = "espeak"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append(text)
            return real_wav

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("espeak", _SpyEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.4,
        announce_text="Yes?", announce_engine="espeak",
    )
    execute_desire(d, fake_reachy, reg)
    assert synth_calls == ["Yes?"], f"expected one espeak synth, got {synth_calls!r}"


# ============================================================================
# M86.2 — tts_only (guard motor-pause): speak, NEVER move motors
# ============================================================================


def test_tts_only_speaks_but_does_not_move(monkeypatch, fake_reachy, tmp_path, announcement_gate):
    """With tts_only=True the executor synthesises + plays the announce but
    performs ZERO motor work: no play_move (the guard patrol is the sole motor
    driver while engaged)."""
    reg = _stub_registry(emotions=("welcoming1",))
    real_wav = tmp_path / "announce.wav"
    real_wav.write_bytes(b"WAV")

    synth_calls: list[tuple[str, str | None]] = []

    class _SpyEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append((text, voice))
            return real_wav

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", _SpyEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.5,
        announce_text="Entering guard mode. I'll keep watch.",
        announce_engine="piper",
    )
    execute_desire(d, fake_reachy, reg, tts_only=True)

    # Spoke (synth ran for the announce).
    from reachy_subconscious_expression_app.tts.engines import resolve_announce_voice
    expected_voice = resolve_announce_voice(engine_id="piper")
    assert synth_calls == [("Entering guard mode. I'll keep watch.", expected_voice)]
    # But NEVER moved: no play_move AND no set_target (the two motor-write
    # seams the executor could touch).
    fake_reachy.play_move.assert_not_called()
    fake_reachy.set_target.assert_not_called()


def test_stand_up_straight_marker_applies_neutral_posture(monkeypatch, fake_reachy, tmp_path, neutral_head_sdk):
    """The ``stand_up_straight`` marker squares to the neutral posture via one
    ``goto_target`` — level head (pitch 0), symmetric antenna splay [-a, +a],
    facing forward (yaw 0) — using the SDK's real API (no recorded primitive)."""
    from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
    from reachy_subconscious_expression_app.guard import settings as gs

    monkeypatch.setattr(antenna_mod, "HARD_DISABLE", False)
    monkeypatch.setattr(antenna_mod, "ANTENNA_LISTENING_FILE", tmp_path / "antenna-listening")
    monkeypatch.setattr(antenna_mod, "ANTENNA_WRITES_FILE", tmp_path / "antenna-writes")
    antenna_mod.set_allow_writes(True)
    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    monkeypatch.delenv("REACHY_GUARD_STAND_UP_STRAIGHT", raising=False)

    reg = _stub_registry()
    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["stand_up_straight"])
    execute_desire(d, fake_reachy, reg)

    fake_reachy.goto_target.assert_called_once()
    kw = fake_reachy.goto_target.call_args.kwargs
    a = gs.NEUTRAL_ANTENNA_ANGLE_DEFAULT
    assert kw["antennas"] == [-a, a]          # symmetric splay
    assert kw["body_yaw"] == 0.0              # facing forward
    neutral_head_sdk.assert_called_once_with(pitch=gs.neutral_head_up(), degrees=True)
    assert kw["head"] is neutral_head_sdk.return_value
    fake_reachy.play_move.assert_not_called()


def test_nudge_pose_body_yaw_carries_world_look(monkeypatch, fake_reachy, tmp_path):
    """Base yaw is torso. World look = body + neck-relative head yaw so the
    face turns with the body instead of the Stewart stealing the yaw."""
    import math
    import reachy_mini.utils as rmu
    from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
    from reachy_subconscious_expression_app.core import motor_nudge as mn

    pose_file = tmp_path / "nudge-pose.json"
    monkeypatch.setattr(mn, "POSE_FILE", pose_file)
    monkeypatch.setattr(antenna_mod, "allow_writes", lambda: False)
    mn.write_pose({**mn.zero_pose(), "body_yaw": 20.0, "head_yaw": 5.0})

    captured = {}

    def fake_chp(**kwargs):
        captured.update(kwargs)
        import numpy as np
        return np.eye(4)

    monkeypatch.setattr(rmu, "create_head_pose", fake_chp)

    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["nudge_pose"])
    execute_desire(d, fake_reachy, _stub_registry())
    fake_reachy.goto_target.assert_called_once()
    kw = fake_reachy.goto_target.call_args.kwargs
    assert abs(kw["body_yaw"] - math.radians(20.0)) < 1e-6
    assert captured.get("yaw") == 25.0
    assert captured.get("degrees") is True


def test_stand_up_straight_omits_antennas_when_hard_disabled(monkeypatch, fake_reachy, tmp_path, neutral_head_sdk):
    from reachy_subconscious_expression_app.behaviours import antenna as antenna_mod
    from reachy_subconscious_expression_app.guard import settings as gs

    monkeypatch.setattr(antenna_mod, "HARD_DISABLE", True)
    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    monkeypatch.delenv("REACHY_GUARD_STAND_UP_STRAIGHT", raising=False)

    reg = _stub_registry()
    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["stand_up_straight"])
    execute_desire(d, fake_reachy, reg)
    kw = fake_reachy.goto_target.call_args.kwargs
    assert "antennas" not in kw
    assert kw["body_yaw"] == 0.0


def test_stand_up_straight_with_no_reachy_returns_none(monkeypatch, tmp_path):
    """``stand_up_straight`` with reachy=None must be a graceful no-op: the
    executor returns None without crashing (there is no motor handle to drive,
    so there is nothing to do)."""
    from reachy_subconscious_expression_app.guard import settings as gs

    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")

    reg = _stub_registry()
    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["stand_up_straight"])
    plan = execute_desire(d, None, reg)
    assert plan is None


def test_stand_up_straight_goto_target_failure_is_swallowed(monkeypatch, fake_reachy, tmp_path, neutral_head_sdk):
    """If the direct-motion call blows up (e.g. create_head_pose / goto_target
    raises), the ``stand_up_straight`` branch must swallow it and return None —
    no exception may escape into the run loop."""
    from reachy_subconscious_expression_app.guard import settings as gs

    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")

    fake_reachy.goto_target.side_effect = RuntimeError("motors offline")

    reg = _stub_registry()
    d = MotionDesire(source="reaction", intent="calm", intensity=0.2,
                     primitives=["stand_up_straight"])
    plan = execute_desire(d, fake_reachy, reg)  # must NOT raise
    assert plan is None
    fake_reachy.goto_target.assert_called_once()
    fake_reachy.play_move.assert_not_called()


def test_urgent_broadcast_pauses_then_resumes_media(monkeypatch, fake_reachy):
    calls = []
    monkeypatch.setattr(
        motion_executor, "_max_volume_for_urgent", lambda: calls.append("vol"))
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.urgent_media.pause_if_playing",
        lambda: calls.append("pause") or True,
    )
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.integrations.urgent_media.resume_if_paused",
        lambda was: calls.append(("resume", was)),
    )
    monkeypatch.setattr(motion_executor, "_speak_only", lambda d: calls.append("speak"))
    d = MotionDesire(
        source="reaction", intent="alert", intensity=0.8,
        announce_text="walk poopy", urgent_broadcast=True,
        primitives=["welcoming1"],
    )
    execute_desire(d, fake_reachy, _stub_registry(), tts_only=True)
    assert calls == ["vol", "pause", "speak", ("resume", True)]


def test_log_activity_failure_does_not_break_execute(monkeypatch, fake_reachy):
    """The activity-diary hook at the end of execute_desire is best-effort:
    a raising log_activity must not disturb the motor path — the desire still
    completes and its plan is returned."""
    from reachy_subconscious_expression_app.behaviours import activity_diary as ad

    def _boom(**kwargs):
        raise RuntimeError("diary on fire")
    monkeypatch.setattr(ad, "log_activity", _boom)

    reg = _stub_registry(emotions=("welcoming1",))
    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    plan = execute_desire(d, fake_reachy, reg)  # must NOT raise
    assert plan is not None
    assert plan.primitive_name == "welcoming1"
    fake_reachy.play_move.assert_called_once()


def test_tts_only_false_plays_motion_byte_for_byte(monkeypatch, fake_reachy):
    """Default (tts_only=False) is unchanged: a desire with a resolvable
    primitive plays motion (play_move called). Guards the byte-for-byte default."""
    reg = _stub_registry(emotions=("welcoming1",))
    d = MotionDesire(source="tool_call", intent="greet", intensity=0.5)
    plan = execute_desire(d, fake_reachy, reg)  # tts_only defaults False
    assert plan is not None
    fake_reachy.play_move.assert_called_once()


def test_tts_only_announce_only_desire_still_speaks(monkeypatch, fake_reachy, tmp_path, announcement_gate):
    """The guard enter/exit announce is a TTS-only desire (no primitive). It
    MUST still speak while paused — the announce is the whole point."""
    reg = _stub_registry(emotions=("welcoming1",))
    real_wav = tmp_path / "leave.wav"
    real_wav.write_bytes(b"WAV")

    spoke: list[str] = []

    class _SpyEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            spoke.append(text)
            return real_wav

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", _SpyEngine()),
    )

    # Mirrors _enqueue_announce_desire(..., with_primitive=False): announce
    # text, NO primitives list.
    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.5,
        announce_text="Leaving guard mode.", announce_engine="piper",
        primitives=[],
    )
    execute_desire(d, fake_reachy, reg, tts_only=True)

    assert spoke == ["Leaving guard mode."]
    fake_reachy.play_move.assert_not_called()


def test_tts_only_no_announce_is_silent_noop(fake_reachy):
    """A tts_only desire with NO announce_text does nothing (no speech, no
    motion) — e.g. the patrol's idle-expression desire while paused. It must
    NOT move motors."""
    reg = _stub_registry(emotions=("welcoming1",))
    d = MotionDesire(source="reaction", intent="calm", intensity=0.3,
                     primitives=["welcoming1"])
    plan = execute_desire(d, fake_reachy, reg, tts_only=True)
    assert plan is None
    fake_reachy.play_move.assert_not_called()


def test_tts_only_uses_wake_cache_when_available(monkeypatch, fake_reachy):
    """A tts_only announce that matches a cached phrase + voice plays the cached
    WAV and skips synth (the self-announce stays instant even while paused)."""
    reg = _stub_registry(emotions=("welcoming1",))
    voice = "en_US-lessac-low"
    _seed_cache("Yes?", voice)
    monkeypatch.setattr(motion_executor, "_persona_voice_or_none", lambda: voice)

    synth_calls: list[str] = []

    class _SpyEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            synth_calls.append(text)
            return Path("/never/written.wav")

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", _SpyEngine()),
    )

    d = MotionDesire(
        source="reaction", intent="greet", intensity=0.4,
        announce_text="Yes?", announce_engine="piper",
    )
    execute_desire(d, fake_reachy, reg, tts_only=True)
    assert synth_calls == [], "cache hit should skip synth even on the tts_only path"
    fake_reachy.play_move.assert_not_called()


# ============================================================================
# M55.3 — notification synth-first ordering
# ============================================================================


def _make_engine_with_event(synth_block: threading.Event,
                            ts_log: list[tuple[str, float]],
                            wav_path: Path):
    """Build a fake engine whose synthesize_to_wav blocks on the given event.

    Used to time-stamp when synth runs vs when play_move runs so the test
    can assert the M55.3 ordering (synth completes BEFORE play_move).
    """
    class _BlockEngine:
        engine_id = "piper"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            ts_log.append(("synth_start", time.monotonic()))
            synth_block.wait(timeout=5.0)  # released by the test
            ts_log.append(("synth_done", time.monotonic()))
            return wav_path
    return _BlockEngine()


def test_notif_source_uses_synth_first_ordering(monkeypatch, fake_reachy, tmp_path, announcement_gate):
    """Notification-shaped desire: synth must finish BEFORE play_move runs."""
    reg = _stub_registry(emotions=("welcoming1",))
    wav = tmp_path / "fake.wav"
    wav.write_bytes(b"WAV")
    monkeypatch.delenv("REACHY_NOTIF_TTS_FIRST", raising=False)  # default ON

    ts_log: list[tuple[str, float]] = []
    synth_gate = threading.Event()
    engine = _make_engine_with_event(synth_gate, ts_log, wav)

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", engine),
    )

    def _spy_play_move(move):
        ts_log.append(("play_move", time.monotonic()))
    fake_reachy.play_move.side_effect = _spy_play_move

    d = MotionDesire(
        source="reaction", intent="alert", intensity=0.5,
        announce_text="The front door just opened.",
        announce_engine="piper",
        context=MotionDesireContext(tool_call_id="notify:ha:binary_sensor.front_door"),
    )

    # Run execute_desire in a worker so we can pre-release the synth gate
    # without the executor deadlocking on it.
    thread = threading.Thread(
        target=lambda: execute_desire(d, fake_reachy, reg),
        daemon=True,
    )
    thread.start()
    # Let the synth-first branch hit synthesize_to_wav.
    time.sleep(0.05)
    # At this point play_move MUST NOT have been called yet.
    pre_release_events = [e for e, _ in ts_log]
    assert "synth_start" in pre_release_events, \
        f"executor never reached synth (events={pre_release_events!r})"
    assert "play_move" not in pre_release_events, \
        ("M55.3 violation: play_move fired before synth completed "
         f"(events={pre_release_events!r})")
    # Release synth → executor proceeds to play_move.
    synth_gate.set()
    thread.join(timeout=5.0)
    assert not thread.is_alive(), "executor never returned"

    # Final ordering: synth_done strictly before play_move.
    by_event = {e: t for e, t in ts_log}
    assert by_event["synth_done"] <= by_event["play_move"], (
        f"synth_done @ {by_event['synth_done']} not before play_move @ "
        f"{by_event['play_move']}"
    )


def test_chat_reply_keeps_parallel_path(monkeypatch, fake_reachy, tmp_path, announcement_gate):
    """Non-notification (e.g. tool_call answer) keeps M22.7 parallel-headstart.

    Distinguishing trait: motion can start while synth is still in flight,
    because synth runs on the _synth_pool thread. We verify this by giving
    the test a synth that blocks indefinitely; if the chat-reply path is
    correctly parallel, play_move STILL fires (and we proceed to clean up).
    """
    reg = _stub_registry(emotions=("welcoming1",))
    wav = tmp_path / "chat.wav"
    wav.write_bytes(b"WAV")
    monkeypatch.delenv("REACHY_NOTIF_TTS_FIRST", raising=False)

    ts_log: list[tuple[str, float]] = []
    synth_gate = threading.Event()
    engine = _make_engine_with_event(synth_gate, ts_log, wav)

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", engine),
    )

    def _spy_play_move(move):
        ts_log.append(("play_move", time.monotonic()))
    fake_reachy.play_move.side_effect = _spy_play_move

    d = MotionDesire(
        source="tool_call", intent="answer", intensity=0.5,
        announce_text="The answer is forty-two.",
        announce_engine="piper",
        # Plain chat tool_call context — NOT a notification.
        context=MotionDesireContext(tool_call_id="chat-turn-123"),
    )

    thread = threading.Thread(
        target=lambda: execute_desire(d, fake_reachy, reg),
        daemon=True,
    )
    thread.start()
    # Give the synth thread a moment to start blocking, then watch the
    # motion fire even with synth still in flight.
    time.sleep(0.2)
    events_so_far = [e for e, _ in ts_log]
    assert "synth_start" in events_so_far
    assert "play_move" in events_so_far, (
        "M22.7 parallel-headstart violated: play_move did NOT fire while "
        f"synth was still blocked (events={events_so_far!r})"
    )
    # Cleanup: release synth so the executor finishes.
    synth_gate.set()
    thread.join(timeout=5.0)


def test_notif_with_env_opt_out_reverts_to_parallel(monkeypatch, fake_reachy, tmp_path):
    """REACHY_NOTIF_TTS_FIRST=0 → notifications use parallel-headstart again."""
    reg = _stub_registry(emotions=("welcoming1",))
    wav = tmp_path / "notif.wav"
    wav.write_bytes(b"WAV")
    monkeypatch.setenv("REACHY_NOTIF_TTS_FIRST", "0")

    ts_log: list[tuple[str, float]] = []
    synth_gate = threading.Event()
    engine = _make_engine_with_event(synth_gate, ts_log, wav)

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("piper", engine),
    )
    def _spy_play_move(move):
        ts_log.append(("play_move", time.monotonic()))
    fake_reachy.play_move.side_effect = _spy_play_move

    d = MotionDesire(
        source="reaction", intent="alert", intensity=0.5,
        announce_text="The front door just opened.",
        announce_engine="piper",
        context=MotionDesireContext(tool_call_id="notify:ha:binary_sensor.front_door"),
    )

    thread = threading.Thread(
        target=lambda: execute_desire(d, fake_reachy, reg),
        daemon=True,
    )
    thread.start()
    time.sleep(0.2)
    # With the env opt-out, this notification should behave like a chat
    # reply: motion fires while synth is still blocked.
    events_so_far = [e for e, _ in ts_log]
    assert "play_move" in events_so_far, (
        "REACHY_NOTIF_TTS_FIRST=0 should revert to parallel-headstart, but "
        f"play_move did not fire while synth was blocked (events={events_so_far!r})"
    )
    synth_gate.set()
    thread.join(timeout=5.0)
