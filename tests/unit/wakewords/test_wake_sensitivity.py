"""Contract tests for M89 — the sleep→wake sensitivity schedule.

Drive :class:`WakeSensitivitySchedule` with an injected synthetic clock
(the ``now`` argument on every query) instead of real time, so each phase
boundary is pinned exactly. The schedule is pure (no I/O, no threads, no
robot), so these are fast unit tests.

Phase map (default knobs), measured from ``engage(now=T0)``:

    [T0,           T0+10s)            lockout      — locked, sensitivity 0
    [T0+10s,       T0+10s+3600s)      plateau      — sensitivity 0
    [T0+10s+3600s, T0+10s+3600s+86400s) ramp       — sensitivity 0 → 1
    >= end-of-ramp                    normal       — sensitivity 1
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.wakewords import sensitivity as sens_mod
from reachy_subconscious_expression_app.wakewords.sensitivity import (
    DEFAULT_LOCKOUT_S,
    DEFAULT_LOWSENS_S,
    DEFAULT_MAX_THRESH_DELTA,
    DEFAULT_RAMP_S,
    WakeSensitivitySchedule,
)

# Arbitrary non-zero epoch to prove the curve is relative to sleep_start,
# not to t=0.
T0 = 1_000_000.0

# Phase boundaries with default knobs.
LOCKOUT_END = T0 + DEFAULT_LOCKOUT_S                       # 10 s
PLATEAU_END = LOCKOUT_END + DEFAULT_LOWSENS_S             # 10 s + 1 h
RAMP_END = PLATEAU_END + DEFAULT_RAMP_S                   # ... + 24 h
RAMP_MID = PLATEAU_END + DEFAULT_RAMP_S / 2.0             # midpoint of ramp

BASE = 0.5  # representative base detector threshold


@pytest.fixture
def sched() -> WakeSensitivitySchedule:
    return WakeSensitivitySchedule()


# ---- not engaged = identity / normal ------------------------------------

def test_not_engaged_defaults(sched):
    """Fresh schedule is the identity: not locked, full sensitivity, base
    threshold returned unchanged."""
    assert sched.engaged is False
    assert sched.sleep_start is None
    assert sched.is_locked(now=T0) is False
    assert sched.sensitivity(now=T0) == 1.0
    assert sched.effective_threshold(BASE, now=T0) == BASE


def test_not_engaged_threshold_unchanged_for_various_bases(sched):
    """When not engaged, effective_threshold is byte-for-byte the base for
    any base value (default wake path must be untouched)."""
    for base in (0.0, 0.1, 0.5, 0.9, 0.95, 1.0):
        assert sched.effective_threshold(base, now=T0) == base


# ---- engage: lockout phase ----------------------------------------------

def test_engage_records_state(sched):
    sched.engage(now=T0)
    assert sched.engaged is True
    assert sched.sleep_start == T0


def test_locked_for_first_10s(sched):
    """is_locked is True from engage through just-before the 10 s edge,
    and False at/after the edge."""
    sched.engage(now=T0)
    assert sched.is_locked(now=T0) is True            # at sleep instant
    assert sched.is_locked(now=T0 + 5.0) is True      # mid-lockout
    assert sched.is_locked(now=LOCKOUT_END - 0.001) is True   # just inside
    assert sched.is_locked(now=LOCKOUT_END) is False  # boundary is exclusive
    assert sched.is_locked(now=LOCKOUT_END + 1.0) is False    # after


def test_sensitivity_zero_during_lockout(sched):
    sched.engage(now=T0)
    assert sched.sensitivity(now=T0) == 0.0
    assert sched.sensitivity(now=T0 + 5.0) == 0.0
    assert sched.sensitivity(now=LOCKOUT_END - 0.001) == 0.0


# ---- engage: least-sensitive plateau ------------------------------------

def test_sensitivity_zero_through_plateau(sched):
    """Sensitivity stays 0 across the whole [10s, 10s+60min) window."""
    sched.engage(now=T0)
    assert sched.sensitivity(now=LOCKOUT_END) == 0.0             # plateau start
    assert sched.sensitivity(now=LOCKOUT_END + 60.0) == 0.0
    assert sched.sensitivity(now=PLATEAU_END - 0.001) == 0.0     # just before ramp


def test_not_locked_but_zero_sensitivity_in_plateau(sched):
    """During the plateau the wake CAN fire (not locked) but is hardest."""
    sched.engage(now=T0)
    assert sched.is_locked(now=LOCKOUT_END + 60.0) is False
    assert sched.sensitivity(now=LOCKOUT_END + 60.0) == 0.0


# ---- engage: linear ramp 0 -> 1 -----------------------------------------

def test_ramp_starts_at_zero(sched):
    sched.engage(now=T0)
    assert sched.sensitivity(now=PLATEAU_END) == pytest.approx(0.0)


def test_ramp_midpoint_is_half(sched):
    """Midpoint of the 24 h ramp ~= 0.5."""
    sched.engage(now=T0)
    assert sched.sensitivity(now=RAMP_MID) == pytest.approx(0.5)


def test_ramp_quarter_and_three_quarter(sched):
    """Linear ramp: 25% through -> 0.25, 75% through -> 0.75."""
    sched.engage(now=T0)
    q = PLATEAU_END + DEFAULT_RAMP_S * 0.25
    tq = PLATEAU_END + DEFAULT_RAMP_S * 0.75
    assert sched.sensitivity(now=q) == pytest.approx(0.25)
    assert sched.sensitivity(now=tq) == pytest.approx(0.75)


def test_sensitivity_one_after_ramp(sched):
    """At and after the end of the ramp, sensitivity is exactly 1.0."""
    sched.engage(now=T0)
    assert sched.sensitivity(now=RAMP_END) == 1.0
    assert sched.sensitivity(now=RAMP_END + 1.0) == 1.0
    assert sched.sensitivity(now=RAMP_END + DEFAULT_RAMP_S) == 1.0


def test_sensitivity_always_in_unit_interval(sched):
    """Sweep the whole curve; sensitivity never leaves [0, 1]."""
    sched.engage(now=T0)
    span = RAMP_END - T0
    for i in range(0, 101):
        t = T0 + span * (i / 100.0)
        s = sched.sensitivity(now=t)
        assert 0.0 <= s <= 1.0


# ---- effective_threshold ------------------------------------------------

def test_effective_threshold_hardest_during_floor(sched):
    """Through lockout + plateau (sensitivity 0) the threshold is raised by
    the full MAX_THRESH_DELTA."""
    sched.engage(now=T0)
    expected = BASE + DEFAULT_MAX_THRESH_DELTA
    assert sched.effective_threshold(BASE, now=T0) == pytest.approx(expected)
    assert sched.effective_threshold(BASE, now=LOCKOUT_END) == pytest.approx(expected)
    assert sched.effective_threshold(BASE, now=PLATEAU_END - 0.001) == pytest.approx(expected)


def test_effective_threshold_back_to_base_after_ramp(sched):
    """After the ramp (sensitivity 1) the threshold relaxes back to base."""
    sched.engage(now=T0)
    assert sched.effective_threshold(BASE, now=RAMP_END) == pytest.approx(BASE)
    assert sched.effective_threshold(BASE, now=RAMP_END + 100.0) == pytest.approx(BASE)


def test_effective_threshold_midpoint(sched):
    """At ramp midpoint (sensitivity ~0.5) half the delta is applied."""
    sched.engage(now=T0)
    expected = BASE + 0.5 * DEFAULT_MAX_THRESH_DELTA
    assert sched.effective_threshold(BASE, now=RAMP_MID) == pytest.approx(expected)


def test_effective_threshold_monotonic_non_increasing(sched):
    """As time passes the effective threshold never goes up (sensitivity is
    non-decreasing, so the bump is non-increasing)."""
    sched.engage(now=T0)
    span = RAMP_END - T0
    prev = sched.effective_threshold(BASE, now=T0)
    for i in range(1, 201):
        t = T0 + span * (i / 200.0)
        cur = sched.effective_threshold(BASE, now=t)
        assert cur <= prev + 1e-12, f"threshold rose at t-offset {t - T0}"
        prev = cur


def test_effective_threshold_clamped_below_ceiling(sched):
    """A high base + full delta is clamped strictly below 0.999 so the
    detector is never made permanently deaf."""
    sched.engage(now=T0)
    # base 0.95 + 0.30 delta = 1.25 -> clamped.
    clamped = sched.effective_threshold(0.95, now=T0)
    assert clamped == pytest.approx(0.999)
    assert clamped < 1.0


def test_effective_threshold_clamp_with_large_env_delta(sched, monkeypatch):
    """Even with an over-tuned delta the clamp holds (and the not-deaf
    invariant survives)."""
    monkeypatch.setenv("REACHY_WAKE_MAX_THRESH_DELTA", "5.0")
    sched.engage(now=T0)
    assert sched.effective_threshold(BASE, now=T0) == pytest.approx(0.999)


# ---- clear() restores normal --------------------------------------------

def test_clear_restores_normal_mid_curve(sched):
    """clear() during the hardest phase snaps everything back to normal so an
    active session is never suppressed."""
    sched.engage(now=T0)
    # Sanity: hardest right now.
    assert sched.is_locked(now=T0) is True
    assert sched.sensitivity(now=T0) == 0.0

    sched.clear()

    assert sched.engaged is False
    assert sched.sleep_start is None
    assert sched.is_locked(now=T0) is False
    assert sched.sensitivity(now=T0) == 1.0
    assert sched.effective_threshold(BASE, now=T0) == BASE


def test_clear_is_idempotent(sched):
    sched.clear()
    sched.clear()
    assert sched.engaged is False
    assert sched.sensitivity(now=T0) == 1.0


def test_re_engage_restarts_curve_fresh(sched):
    """A second engage re-stamps sleep_start so the full lockout + plateau
    starts over from the new sleep instant (the next sleep restarts fresh)."""
    sched.engage(now=T0)
    # Jump far enough that the first curve would be fully normal again.
    assert sched.sensitivity(now=RAMP_END + 10.0) == 1.0
    # Re-sleep at a later instant.
    t1 = RAMP_END + 10.0
    sched.engage(now=t1)
    assert sched.sleep_start == t1
    # Locked again relative to the NEW sleep_start.
    assert sched.is_locked(now=t1) is True
    assert sched.is_locked(now=t1 + DEFAULT_LOCKOUT_S - 0.001) is True
    assert sched.sensitivity(now=t1) == 0.0


# ---- env overrides honoured (read at call time) -------------------------

def test_env_override_lockout(sched, monkeypatch):
    """REACHY_WAKE_LOCKOUT_S extends/shrinks the hard lockout, read live."""
    monkeypatch.setenv("REACHY_WAKE_LOCKOUT_S", "30.0")
    sched.engage(now=T0)
    assert sched.lockout_s == 30.0
    assert sched.is_locked(now=T0 + 20.0) is True       # would be unlocked at default 10s
    assert sched.is_locked(now=T0 + 30.0) is False


def test_env_override_lowsens_window(sched, monkeypatch):
    """REACHY_WAKE_LOWSENS_S changes how long sensitivity stays at 0."""
    monkeypatch.setenv("REACHY_WAKE_LOCKOUT_S", "10.0")
    monkeypatch.setenv("REACHY_WAKE_LOWSENS_S", "100.0")
    sched.engage(now=T0)
    plateau_end = T0 + 10.0 + 100.0
    assert sched.sensitivity(now=plateau_end - 0.001) == 0.0
    # Ramp has begun just past the (shortened) plateau.
    assert sched.sensitivity(now=plateau_end + 1.0) > 0.0


def test_env_override_ramp_midpoint(sched, monkeypatch):
    """REACHY_WAKE_RAMP_S sets the ramp length; midpoint still ~0.5."""
    monkeypatch.setenv("REACHY_WAKE_LOCKOUT_S", "10.0")
    monkeypatch.setenv("REACHY_WAKE_LOWSENS_S", "100.0")
    monkeypatch.setenv("REACHY_WAKE_RAMP_S", "1000.0")
    sched.engage(now=T0)
    plateau_end = T0 + 10.0 + 100.0
    mid = plateau_end + 500.0
    assert sched.sensitivity(now=mid) == pytest.approx(0.5)
    assert sched.sensitivity(now=plateau_end + 1000.0) == 1.0


def test_env_override_max_thresh_delta(sched, monkeypatch):
    """REACHY_WAKE_MAX_THRESH_DELTA scales the threshold bump."""
    monkeypatch.setenv("REACHY_WAKE_MAX_THRESH_DELTA", "0.10")
    sched.engage(now=T0)
    assert sched.max_thresh_delta == 0.10
    assert sched.effective_threshold(BASE, now=T0) == pytest.approx(BASE + 0.10)


def test_env_garbled_falls_back_to_default(sched, monkeypatch):
    """A non-numeric env value falls back to the default knob."""
    monkeypatch.setenv("REACHY_WAKE_LOCKOUT_S", "not-a-number")
    sched.engage(now=T0)
    assert sched.lockout_s == DEFAULT_LOCKOUT_S


def test_env_read_live_after_engage(sched, monkeypatch):
    """Knobs are read at call time, not cached at engage: changing the env
    after engage changes subsequent queries."""
    sched.engage(now=T0)
    assert sched.is_locked(now=T0 + 20.0) is False  # default 10 s lockout passed
    monkeypatch.setenv("REACHY_WAKE_LOCKOUT_S", "60.0")
    assert sched.is_locked(now=T0 + 20.0) is True   # now inside the 60 s lockout


# ---- monotonic clock default (no now arg) -------------------------------

def test_default_clock_monotonic(monkeypatch, sched):
    """When ``now`` is omitted the schedule reads time.monotonic(); patch it
    to confirm the methods don't require an explicit clock."""
    fake = {"t": T0}
    monkeypatch.setattr(sens_mod.time, "monotonic", lambda: fake["t"])
    sched.engage()
    assert sched.sleep_start == T0
    assert sched.is_locked() is True
    fake["t"] = LOCKOUT_END + 1.0
    assert sched.is_locked() is False
    assert sched.sensitivity() == 0.0  # still in plateau
