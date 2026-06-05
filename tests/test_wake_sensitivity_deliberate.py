"""Regression tests for bug14 — M89 wake-sensitivity was TOO aggressive for
INTENTIONAL waking (softened defaults, 2026-06-05).

Live finding: after an auto-sleep the schedule raised the wake threshold by
``MAX_THRESH_DELTA`` (then 0.30) for the whole ``LOWSENS_S`` plateau (then
3600 s = 1 h). Result: ~15 min after the robot auto-slept a person standing in
front of it saying the wakeword *on purpose* could not wake it — the bump was
still near +0.30, suppressing deliberate wakewords, not just stray TV/ambient
noise. The fix softens the DEFAULTS (``MAX_THRESH_DELTA`` 0.30 → 0.12,
``LOWSENS_S`` 3600 → 600 s) while keeping the 10 s hard lockout and leaving
every knob env-overridable.

These tests are written to FAIL on the pre-fix defaults and pass on the
softened ones. They drive :class:`WakeSensitivitySchedule` with an injected
synthetic clock (the ``now`` argument), so they stay pure unit tests — no I/O,
no robot, no audio.

"Deliberate wake" is modelled the way the listener actually gates a wake: a
detector score must *exceed* the effective threshold. A clearly-spoken wakeword
produces a high score (we use 0.85, comfortably above any reasonable base +
the softened bump); the test asserts that score keeps clearing the effective
threshold a few minutes into the plateau.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.wakewords.sensitivity import (
    DEFAULT_LOCKOUT_S,
    DEFAULT_LOWSENS_S,
    DEFAULT_MAX_THRESH_DELTA,
    WakeSensitivitySchedule,
)

# Non-zero epoch so we prove the curve is relative to sleep_start, not t=0.
T0 = 1_000_000.0

# Representative base detector cutoff (okay_nabu et al. ship cutoffs near here).
BASE = 0.5

# A clearly-spoken, DELIBERATE wakeword score: well clear of base and of the
# softened bump, but NOT a near-1.0 outlier. This is the score the bug made
# un-wakeable mid-plateau when the bump was +0.30 (0.5 + 0.30 = 0.80 > 0.85?
# no — but a real near-threshold deliberate wake at ~0.78 WAS blocked). We pick
# 0.85 so the *intent* is unambiguous: this should always be able to wake.
DELIBERATE_SCORE = 0.85


@pytest.fixture
def sched() -> WakeSensitivitySchedule:
    return WakeSensitivitySchedule()


# ---- the softened defaults themselves -----------------------------------
#
# These pin the new constants directly. They FAIL on the pre-fix code
# (DEFAULT_LOWSENS_S == 3600.0, DEFAULT_MAX_THRESH_DELTA == 0.30) and so are
# the clearest regression guard against a silent revert of the tuning.


def test_softened_default_max_thresh_delta():
    """The max threshold bump is now MODEST (was the over-aggressive 0.30)."""
    assert DEFAULT_MAX_THRESH_DELTA == pytest.approx(0.12)
    # Guard the *intent*, not just the literal: a modest bump, never the old one.
    assert DEFAULT_MAX_THRESH_DELTA < 0.20
    assert DEFAULT_MAX_THRESH_DELTA != 0.30


def test_softened_default_lowsens_window():
    """The least-sensitive plateau is now SHORT (~10 min, was a full hour)."""
    assert DEFAULT_LOWSENS_S == pytest.approx(600.0)
    # Intent: minutes, not the punishing hour that blocked deliberate waking.
    assert DEFAULT_LOWSENS_S <= 900.0
    assert DEFAULT_LOWSENS_S < 3600.0


def test_hard_lockout_default_unchanged():
    """The 10 s hard lockout is the safety floor and must stay put."""
    assert DEFAULT_LOCKOUT_S == pytest.approx(10.0)


# ---- a deliberate wake stays feasible a few minutes into the window ------


def test_deliberate_wake_feasible_at_fifteen_minutes():
    """The exact live failure: ~15 min after auto-sleep a deliberately-spoken
    wakeword must still clear the effective threshold.

    With the OLD defaults, 15 min (900 s) lands squarely inside the 1 h plateau
    where sensitivity is 0 and the bump is the full +0.30, so the effective
    threshold is 0.80 — a realistic near-threshold deliberate wake (~0.78) does
    NOT clear it and the robot is effectively un-wakeable. With the softened
    defaults the worst-case bump anywhere in the window is only +0.12 (effective
    threshold 0.62), which a clearly-spoken wakeword clears with comfortable
    margin. The 24 h ramp is intentionally long, so at 15 min the bump is still
    close to its max — the fix is that the *max itself* is now small, not that
    it has decayed by 15 min.
    """
    sched = WakeSensitivitySchedule()
    sched.engage(now=T0)
    fifteen_min = T0 + 15 * 60.0

    eff = sched.effective_threshold(BASE, now=fifteen_min)

    # A deliberate wakeword clears the bar with margin (FAILS pre-fix: eff would
    # be 0.80 and the margin for a realistic deliberate wake vanishes).
    assert DELIBERATE_SCORE > eff, (
        f"deliberate wake (score {DELIBERATE_SCORE}) must clear the effective "
        f"threshold {eff:.3f} fifteen minutes after auto-sleep"
    )
    assert DELIBERATE_SCORE - eff > 0.15, (
        f"deliberate wake must clear with comfortable margin, got "
        f"{DELIBERATE_SCORE - eff:.3f} over threshold {eff:.3f}"
    )
    # The bump fifteen minutes in is bounded by the softened max — never the old
    # +0.30. This is the assertion that fails on the pre-fix code (where the bump
    # at 15 min is still the full 0.30, deep in the old hour-long plateau).
    assert eff - BASE <= DEFAULT_MAX_THRESH_DELTA + 1e-9
    assert eff - BASE < 0.15, (
        f"fifteen minutes in, the threshold bump {eff - BASE:.3f} must be "
        "modest — a deliberate wake should be easy, not stonewalled"
    )


def test_threshold_only_modestly_raised_a_few_minutes_in():
    """A few minutes into the window the bump is at most MAX_THRESH_DELTA, which
    is now small enough that a clearly-spoken wakeword still clears it.

    At 3 min (180 s) we are still on the least-sensitive plateau (lockout 10 s +
    plateau 600 s spans [10, 610) s), so sensitivity is 0 and the bump is the
    full ``MAX_THRESH_DELTA``. The point of the fix is that this *worst-case*
    bump is now modest: base + 0.12 = 0.62, which a deliberate 0.85 still beats.
    """
    sched = WakeSensitivitySchedule()
    sched.engage(now=T0)
    three_min = T0 + 3 * 60.0

    eff = sched.effective_threshold(BASE, now=three_min)

    # Hardest point in the (short) plateau == base + the softened max bump.
    assert eff == pytest.approx(BASE + DEFAULT_MAX_THRESH_DELTA)
    # Even at its hardest, a deliberate wakeword clears it.
    assert DELIBERATE_SCORE > eff
    # And the absolute bump is modest (fails on the old 0.30 default).
    assert eff - BASE <= 0.12 + 1e-9


# ---- decays back to base after the (short) window ------------------------


def test_threshold_decays_to_base_after_window():
    """Well past the plateau + ramp the effective threshold is back to base —
    the curve fully releases, exactly as before (this behaviour is unchanged,
    asserted here to bound the softened window from the far side)."""
    sched = WakeSensitivitySchedule()
    sched.engage(now=T0)
    floor_end = T0 + DEFAULT_LOCKOUT_S + DEFAULT_LOWSENS_S
    # The pure-schedule ramp length is read from the same default; jump a full
    # day past the plateau to be unambiguously past the ramp.
    way_past = floor_end + 86_400.0 + 1.0
    assert sched.effective_threshold(BASE, now=way_past) == pytest.approx(BASE)
    assert sched.sensitivity(now=way_past) == 1.0


def test_plateau_is_short_minutes_not_an_hour():
    """Just past the 10 min plateau the curve has started releasing; at the old
    1 h mark it is well up the ramp (not still pinned at 0).

    Pre-fix, sensitivity at 11 min is 0.0 (deep in the 1 h plateau) so this
    fails; post-fix the 10 min plateau is over and the ramp has begun.
    """
    sched = WakeSensitivitySchedule()
    sched.engage(now=T0)
    floor_end = T0 + DEFAULT_LOCKOUT_S + DEFAULT_LOWSENS_S  # end of plateau
    just_after = floor_end + 1.0
    # Ramp has begun: sensitivity strictly above 0 and threshold below the
    # fully-raised value.
    assert sched.sensitivity(now=just_after) > 0.0
    assert sched.effective_threshold(BASE, now=just_after) < BASE + DEFAULT_MAX_THRESH_DELTA


# ---- the hard lockout still blocks an immediate re-wake ------------------


def test_hard_lockout_still_blocks_immediate_rewake():
    """Softening the plateau must NOT touch the 10 s hard lockout: a wake right
    after sleep is still unconditionally blocked (the safety floor), even for a
    very strong score."""
    sched = WakeSensitivitySchedule()
    sched.engage(now=T0)
    # Immediately and mid-lockout: locked.
    assert sched.is_locked(now=T0) is True
    assert sched.is_locked(now=T0 + DEFAULT_LOCKOUT_S / 2.0) is True
    # Just inside the (exclusive) edge: still locked.
    assert sched.is_locked(now=T0 + DEFAULT_LOCKOUT_S - 0.001) is True
    # During the lockout sensitivity is 0 → even a perfect score is gated by
    # is_locked upstream; the bump is the full (softened) delta here.
    assert sched.sensitivity(now=T0 + 2.0) == 0.0
    # The edge is exclusive: once 10 s passes the hard lock is gone (the
    # plateau is least-sensitive but does NOT report locked).
    assert sched.is_locked(now=T0 + DEFAULT_LOCKOUT_S) is False


def test_env_override_can_restore_old_aggressive_shape(sched, monkeypatch):
    """The knobs stay env-overridable: a deployment can dial the old aggressive
    1 h / +0.30 shape back if it really wants to (proves the fix is a default
    change, not a hard-coded weakening)."""
    monkeypatch.setenv("REACHY_WAKE_LOWSENS_S", "3600.0")
    monkeypatch.setenv("REACHY_WAKE_MAX_THRESH_DELTA", "0.30")
    sched.engage(now=T0)
    assert sched.lowsens_s == pytest.approx(3600.0)
    assert sched.max_thresh_delta == pytest.approx(0.30)
    # 15 min in is back inside the (restored) 1 h plateau: full +0.30 bump.
    fifteen_min = T0 + 15 * 60.0
    assert sched.effective_threshold(BASE, now=fifteen_min) == pytest.approx(BASE + 0.30)
