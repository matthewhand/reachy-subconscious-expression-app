"""M47 — bounded wait-for-silence before spoken announcements.

Covers the politeness-wait in ``subconscious/motion_executor.py``:

- the loudness predicate over the M50.1 ambient-noise contract fields
  (``ts`` / ``rms_now`` / ``rms_5min_avg`` / ``suppressed`` / ``thresholds``);
- the bounded wait loop (injected clock, zero real sleeps anywhere here);
- the skip conditions: no announce, non-interruptible (critical proxy),
  missing/stale/suppressed contract;
- env tunables REACHY_ANNOUNCE_WAIT_S / REACHY_ANNOUNCE_LOUD_RATIO /
  REACHY_ANNOUNCE_LOUD_FLOOR;
- integration through ``execute_desire`` (full pipeline + tts_only path).
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.expression.primitives import Primitive, PrimitiveRegistry
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious import motion_executor
from reachy_subconscious_expression_app.subconscious.motion_executor import (
    ANNOUNCE_AMBIENT_STALE_S,
    ANNOUNCE_WAIT_DEFAULT_S,
    ANNOUNCE_WAIT_STEP_S,
    _ambient_is_loud,
    _announce_wait_cap_s,
    _read_ambient_snapshot,
    _wait_for_quiet_before_announce,
    execute_desire,
)

NOW = 1_750_000_000.0  # arbitrary fixed epoch for injected clocks


# --- helpers ----------------------------------------------------------------


class FakeClock:
    """Injected clock: now() + sleep() advance together; records sleeps."""

    def __init__(self, start: float = NOW):
        self.t = start
        self.sleeps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.t += s


def _snap(rms_now=0.2, avg=0.02, ts=NOW, suppressed=False, thresholds=None,
          **extra):
    """Build a contract snapshot shaped like ambient_noise's publish blob."""
    d = {
        "ts": ts,
        "rms_now": rms_now,
        "rms_5min_avg": avg,
        "rms_30min_avg": avg,
        "classification": "loud",
        "samples_n": 100,
        "suppressed": suppressed,
    }
    if thresholds is not None:
        d["thresholds"] = thresholds
    d.update(extra)
    return d


def _desire(**kw):
    kw.setdefault("source", "reaction")
    kw.setdefault("intent", "alert")
    kw.setdefault("announce_text", "heads up")
    return MotionDesire(**kw)


def _reader(*snaps):
    """Reader that yields the given snapshots in order, repeating the last."""
    seq = list(snaps)
    calls = {"n": 0}

    def read():
        i = min(calls["n"], len(seq) - 1)
        calls["n"] += 1
        return seq[i]

    read.calls = calls  # type: ignore[attr-defined]
    return read


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for var in ("REACHY_ANNOUNCE_WAIT_S", "REACHY_ANNOUNCE_LOUD_RATIO",
                "REACHY_ANNOUNCE_LOUD_FLOOR", "REACHY_AMBIENT_NOISE_FILE"):
        monkeypatch.delenv(var, raising=False)


# === loudness predicate ======================================================


def test_loud_when_rms_spikes_above_baseline():
    assert _ambient_is_loud(_snap(rms_now=0.2, avg=0.02), now=NOW) is True


def test_quiet_below_absolute_floor():
    # rms below the default 0.025 quiet boundary can never be "loud",
    # even against a ~0 baseline.
    assert _ambient_is_loud(_snap(rms_now=0.01, avg=0.0), now=NOW) is False


def test_quiet_when_within_ratio_of_baseline():
    # 0.03 is above the floor but only 1.5x the 5-min average (< 2.0 ratio):
    # a steadily-noisy room is NOT a spike — do not wait.
    assert _ambient_is_loud(_snap(rms_now=0.03, avg=0.02), now=NOW) is False


def test_loud_floor_only_baseline_zero():
    # Fresh boot: avg 0 → anything at/above the floor counts as loud.
    assert _ambient_is_loud(_snap(rms_now=0.03, avg=0.0), now=NOW) is True


def test_suppressed_is_not_loud():
    # Conv app owns the mic → rms unknown → never delay.
    assert _ambient_is_loud(
        _snap(rms_now=None, suppressed=True), now=NOW) is False
    # Even a (stale-cached) numeric rms must not count while suppressed.
    assert _ambient_is_loud(
        _snap(rms_now=0.5, suppressed=True), now=NOW) is False


def test_stale_snapshot_is_not_loud():
    old = NOW - ANNOUNCE_AMBIENT_STALE_S - 1.0
    assert _ambient_is_loud(_snap(rms_now=0.5, ts=old), now=NOW) is False


def test_fresh_boundary_snapshot_is_loud():
    edge = NOW - ANNOUNCE_AMBIENT_STALE_S  # exactly at the limit → still fresh
    assert _ambient_is_loud(_snap(rms_now=0.5, ts=edge), now=NOW) is True


def test_malformed_snapshots_are_not_loud():
    assert _ambient_is_loud(None, now=NOW) is False
    assert _ambient_is_loud("garbage", now=NOW) is False  # type: ignore[arg-type]
    assert _ambient_is_loud({}, now=NOW) is False
    assert _ambient_is_loud(_snap(rms_now=None), now=NOW) is False
    assert _ambient_is_loud(_snap(rms_now="0.5"), now=NOW) is False
    assert _ambient_is_loud(_snap(rms_now=float("nan")), now=NOW) is False
    assert _ambient_is_loud(_snap(ts=None), now=NOW) is False
    assert _ambient_is_loud(_snap(ts="yesterday"), now=NOW) is False


def test_floor_derived_from_contract_thresholds():
    th = {"silent": 0.01, "quiet": 0.06, "normal": 0.1, "loud": 0.2}
    # 0.04 is loud vs the DEFAULT floor (0.025) but below this room's
    # operator-tuned quiet boundary (0.06) → not loud.
    assert _ambient_is_loud(
        _snap(rms_now=0.04, avg=0.0, thresholds=th), now=NOW) is False
    assert _ambient_is_loud(
        _snap(rms_now=0.07, avg=0.0, thresholds=th), now=NOW) is True


def test_floor_env_override_beats_contract_thresholds(monkeypatch):
    th = {"silent": 0.01, "quiet": 0.06, "normal": 0.1, "loud": 0.2}
    monkeypatch.setenv("REACHY_ANNOUNCE_LOUD_FLOOR", "0.02")
    assert _ambient_is_loud(
        _snap(rms_now=0.04, avg=0.0, thresholds=th), now=NOW) is True


def test_floor_env_invalid_falls_back_to_contract(monkeypatch):
    th = {"silent": 0.01, "quiet": 0.06, "normal": 0.1, "loud": 0.2}
    monkeypatch.setenv("REACHY_ANNOUNCE_LOUD_FLOOR", "not-a-float")
    assert _ambient_is_loud(
        _snap(rms_now=0.04, avg=0.0, thresholds=th), now=NOW) is False


def test_ratio_env_override(monkeypatch):
    # 0.05 vs avg 0.02 = 2.5x → loud at default ratio 2.0...
    assert _ambient_is_loud(_snap(rms_now=0.05, avg=0.02), now=NOW) is True
    # ...but not at ratio 3.0.
    monkeypatch.setenv("REACHY_ANNOUNCE_LOUD_RATIO", "3.0")
    assert _ambient_is_loud(_snap(rms_now=0.05, avg=0.02), now=NOW) is False


def test_ratio_env_invalid_or_nonpositive_falls_back(monkeypatch):
    monkeypatch.setenv("REACHY_ANNOUNCE_LOUD_RATIO", "banana")
    assert _ambient_is_loud(_snap(rms_now=0.03, avg=0.02), now=NOW) is False
    monkeypatch.setenv("REACHY_ANNOUNCE_LOUD_RATIO", "-1")
    assert _ambient_is_loud(_snap(rms_now=0.03, avg=0.02), now=NOW) is False


# === contract reader =========================================================


def test_read_snapshot_honours_env_redirect(tmp_path, monkeypatch):
    f = tmp_path / "ambient.json"
    f.write_text(json.dumps(_snap()))
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_FILE", str(f))
    snap = _read_ambient_snapshot()
    assert snap is not None and snap["rms_now"] == 0.2


@pytest.mark.parametrize("content", [None, "{not json", '["a","list"]', ""])
def test_read_snapshot_degrades_to_none(tmp_path, monkeypatch, content):
    f = tmp_path / "ambient.json"
    if content is not None:
        f.write_text(content)
    monkeypatch.setenv("REACHY_AMBIENT_NOISE_FILE", str(f))
    assert _read_ambient_snapshot() is None


# === wait loop ===============================================================


def test_quiet_room_no_wait():
    clock = FakeClock()
    read = _reader(_snap(rms_now=0.005, avg=0.004))
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


def test_loud_room_waits_to_cap_then_releases():
    clock = FakeClock()
    read = _reader(_snap())  # loud forever
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == pytest.approx(ANNOUNCE_WAIT_DEFAULT_S)
    assert sum(clock.sleeps) == pytest.approx(ANNOUNCE_WAIT_DEFAULT_S)
    # Sleep steps, never one long block (and never a busy-spin).
    assert all(s <= ANNOUNCE_WAIT_STEP_S for s in clock.sleeps)
    assert len(clock.sleeps) == int(ANNOUNCE_WAIT_DEFAULT_S / ANNOUNCE_WAIT_STEP_S)


def test_goes_quiet_mid_wait_plays_early():
    clock = FakeClock()
    quiet = _snap(rms_now=0.005)
    read = _reader(_snap(), _snap(), quiet)  # loud, loud, then quiet
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == pytest.approx(2 * ANNOUNCE_WAIT_STEP_S)
    assert len(clock.sleeps) == 2


def test_noninterruptible_critical_proxy_skips_wait():
    clock = FakeClock()
    read = _reader(_snap())  # loud — but critical must not be delayed
    waited = _wait_for_quiet_before_announce(
        _desire(interruptible=False), read_snapshot_fn=read,
        sleep_fn=clock.sleep, now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []
    assert read.calls["n"] == 0  # doesn't even touch the contract


def test_no_announce_text_skips_wait():
    clock = FakeClock()
    read = _reader(_snap())
    waited = _wait_for_quiet_before_announce(
        _desire(announce_text=None), read_snapshot_fn=read,
        sleep_fn=clock.sleep, now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


def test_missing_contract_skips_wait():
    clock = FakeClock()
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=lambda: None, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


def test_stale_contract_skips_wait():
    clock = FakeClock()
    read = _reader(_snap(rms_now=0.5, ts=NOW - 120.0))
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


def test_wait_cap_env_tunable(monkeypatch):
    monkeypatch.setenv("REACHY_ANNOUNCE_WAIT_S", "1.0")
    clock = FakeClock()
    read = _reader(_snap())
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == pytest.approx(1.0)
    assert len(clock.sleeps) == 4


def test_wait_cap_not_step_multiple_is_exact(monkeypatch):
    monkeypatch.setenv("REACHY_ANNOUNCE_WAIT_S", "0.6")
    clock = FakeClock()
    read = _reader(_snap())
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == pytest.approx(0.6)
    assert clock.sleeps == pytest.approx([0.25, 0.25, 0.1])


@pytest.mark.parametrize("val", ["0", "-2"])
def test_wait_cap_nonpositive_disables(monkeypatch, val):
    monkeypatch.setenv("REACHY_ANNOUNCE_WAIT_S", val)
    clock = FakeClock()
    read = _reader(_snap())
    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=read, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


def test_wait_cap_invalid_env_falls_back_to_default(monkeypatch):
    monkeypatch.setenv("REACHY_ANNOUNCE_WAIT_S", "three-ish")
    assert _announce_wait_cap_s() == ANNOUNCE_WAIT_DEFAULT_S


def test_reader_exception_never_raises_into_motor_loop():
    clock = FakeClock()

    def explode():
        raise RuntimeError("disk fell off")

    waited = _wait_for_quiet_before_announce(
        _desire(), read_snapshot_fn=explode, sleep_fn=clock.sleep,
        now_fn=clock.now)
    assert waited == 0.0
    assert clock.sleeps == []


# === integration through execute_desire =====================================


def _stub_registry():
    return PrimitiveRegistry(
        dances={},
        emotions={"welcoming1": Primitive("emotion", "welcoming1", "", 2.0)},
    )


@pytest.fixture
def fake_reachy():
    return MagicMock()


@pytest.fixture
def _pipeline_stubs(monkeypatch, tmp_path):
    """No real moves, no real synth, no real audio device — robot stays
    silent and still. Returns the list of wavs 'played'."""
    monkeypatch.setattr(motion_executor, "build_move",
                        lambda name, kind: object())
    wav = tmp_path / "tts.wav"
    wav.write_bytes(b"WAV")

    class _Engine:
        engine_id = "espeak"
        def is_available(self): return True
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            return wav

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.engines.get_engine",
        lambda override=None: ("espeak", _Engine()),
    )
    played: list[str] = []

    class _Sink:
        def play_blocking(self, p): played.append(str(p)); return True
        def play_async(self, p):
            played.append(str(p))
            h = MagicMock()
            h.poll.return_value = 0
            h.wait.return_value = 0
            return h

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.tts.audio_sink.get_sink",
        lambda: _Sink(),
    )
    return played


def test_execute_desire_waits_then_plays(fake_reachy, _pipeline_stubs):
    clock = FakeClock()
    read = _reader(_snap())  # loud forever → wait runs to cap, then plays
    plan = execute_desire(
        _desire(), fake_reachy, _stub_registry(),
        announce_wait_read_fn=read,
        announce_wait_sleep_fn=clock.sleep,
        announce_wait_now_fn=clock.now,
    )
    assert plan is not None
    assert sum(clock.sleeps) == pytest.approx(ANNOUNCE_WAIT_DEFAULT_S)
    fake_reachy.play_move.assert_called_once()
    assert _pipeline_stubs  # announcement was still played at the cap


def test_execute_desire_quiet_room_zero_delay(fake_reachy, _pipeline_stubs):
    clock = FakeClock()
    read = _reader(_snap(rms_now=0.005))
    plan = execute_desire(
        _desire(), fake_reachy, _stub_registry(),
        announce_wait_read_fn=read,
        announce_wait_sleep_fn=clock.sleep,
        announce_wait_now_fn=clock.now,
    )
    assert plan is not None
    assert clock.sleeps == []
    fake_reachy.play_move.assert_called_once()


def test_execute_desire_critical_skips_wait(fake_reachy, _pipeline_stubs):
    clock = FakeClock()
    read = _reader(_snap())  # loud — must be ignored for critical
    plan = execute_desire(
        _desire(interruptible=False), fake_reachy, _stub_registry(),
        announce_wait_read_fn=read,
        announce_wait_sleep_fn=clock.sleep,
        announce_wait_now_fn=clock.now,
    )
    assert plan is not None
    assert clock.sleeps == []
    fake_reachy.play_move.assert_called_once()


def test_execute_desire_tts_only_path_also_waits(fake_reachy, _pipeline_stubs):
    clock = FakeClock()
    read = _reader(_snap(), _snap(rms_now=0.005))  # loud once, then quiet
    execute_desire(
        _desire(), fake_reachy, _stub_registry(),
        tts_only=True,
        announce_wait_read_fn=read,
        announce_wait_sleep_fn=clock.sleep,
        announce_wait_now_fn=clock.now,
    )
    assert clock.sleeps == [pytest.approx(ANNOUNCE_WAIT_STEP_S)]
    fake_reachy.play_move.assert_not_called()  # guard owns the motors
    assert _pipeline_stubs  # but it still spoke


def test_execute_desire_no_announce_never_touches_contract(
        fake_reachy, _pipeline_stubs):
    clock = FakeClock()
    read = _reader(_snap())
    plan = execute_desire(
        _desire(announce_text=None), fake_reachy, _stub_registry(),
        announce_wait_read_fn=read,
        announce_wait_sleep_fn=clock.sleep,
        announce_wait_now_fn=clock.now,
    )
    assert plan is not None
    assert read.calls["n"] == 0
    assert clock.sleeps == []
