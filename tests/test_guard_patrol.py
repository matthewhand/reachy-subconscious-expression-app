"""Unit tests for the Guard-mode patrol controller (pure, injected logic).

No robot, no threads — every side effect is a fake recorded on a stub, the
clock and sleep are injected, and the controller is driven one step() at a
time exactly as the guardian would on the single motor-owner thread.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from reachy_subconscious_expression_app.guard.patrol import (
    ONE_DAY_S,
    PatrolController,
    build_sweep_plan,
)


@dataclass
class FakeDetection:
    label: str
    score: float


class Recorder:
    """Collects every injected call so tests can assert on them.

    `frames` is a scripted list of detection-lists, one per detect() call;
    once exhausted it yields [] (nothing seen). This lets a test say exactly
    what each cycle "sees".
    """

    def __init__(self, frames: list[list[FakeDetection]] | None = None) -> None:
        self.frames = list(frames or [])
        self._detect_calls = 0
        self.pans: list[tuple[float, object, float]] = []
        self.sleeps: list[float] = []
        self.captures = 0
        self.announces: list[str] = []
        self.tracks: list[FakeDetection] = []
        self.primitives: list[str] = []
        self._t = 0.0

    # injected callables -------------------------------------------------
    def pan_to(self, yaw, head, dur):
        self.pans.append((yaw, head, dur))

    def capture_frame(self):
        self.captures += 1
        return object()

    def detect(self, frame):
        i = self._detect_calls
        self._detect_calls += 1
        if i < len(self.frames):
            return self.frames[i]
        return []

    def announce(self, text):
        self.announces.append(text)

    def track(self, det):
        self.tracks.append(det)

    def play_primitive(self, name):
        self.primitives.append(name)

    def sleep(self, secs):
        self.sleeps.append(secs)
        self._t += secs

    def now(self):
        return self._t


def make_controller(frames=None, **kw) -> tuple[PatrolController, Recorder]:
    rec = Recorder(frames)
    ctrl = PatrolController(
        pan_to=rec.pan_to,
        capture_frame=rec.capture_frame,
        detect=rec.detect,
        announce=rec.announce,
        track=rec.track,
        play_primitive=rec.play_primitive,
        sleep=rec.sleep,
        now=rec.now,
        **kw,
    )
    return ctrl, rec


# ---- sweep ordering -------------------------------------------------------

def test_sweep_advances_through_positions_in_order_when_nothing_seen():
    ctrl, rec = make_controller()
    plan = ctrl.sweep_plan
    # Run one full lap; nothing is ever detected (empty frames).
    seen_order = []
    for _ in range(len(plan)):
        seen_order.append(ctrl.current_position)
        ctrl.step()
    assert seen_order == plan
    # Each cycle panned to that position and settled before capturing.
    assert [p[0] for p in rec.pans] == [pos[0] for pos in plan]
    assert rec.sleeps == [ctrl.settle_s] * len(plan)
    assert rec.captures == len(plan)


def test_sweep_wraps_around():
    ctrl, rec = make_controller()
    n = len(ctrl.sweep_plan)
    for _ in range(n):
        ctrl.step()
    # After a full lap we're back at the first position.
    assert ctrl.current_position == ctrl.sweep_plan[0]


def test_build_sweep_plan_extents_and_tilt():
    plan = build_sweep_plan(yaw_extent=0.6, head_tilt="up")
    yaws = [p[0] for p in plan]
    assert max(yaws) == pytest.approx(0.6)
    assert min(yaws) == pytest.approx(-0.6)
    assert all(p[1] == "up" for p in plan)


# ---- detection -> tracking ------------------------------------------------

def test_detection_triggers_announce_track_and_tracking_mode():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]])
    assert ctrl.tracking is False
    ctrl.step()
    assert ctrl.tracking is True
    assert rec.announces and "person" in rec.announces[0]
    assert rec.tracks == [det]


def test_detection_tracks_best_scoring_item():
    a = FakeDetection("cat", 0.4)
    b = FakeDetection("person", 0.95)
    ctrl, rec = make_controller(frames=[[a, b]])
    ctrl.step()
    assert rec.tracks == [b]
    assert "person" in rec.announces[0]


def test_detection_resets_idle_counter():
    det = FakeDetection("person", 0.9)
    # First few cycles see nothing, then a detection.
    ctrl, rec = make_controller(frames=[[], [], [det]])
    ctrl.step()
    ctrl.step()
    assert ctrl.idle_cycles == 2
    ctrl.step()
    assert ctrl.idle_cycles == 0


def test_detection_does_not_advance_sweep_position():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]])
    start = ctrl.current_position
    ctrl.step()
    # Position unchanged — we panned there and locked on, didn't move past it.
    assert ctrl.current_position == start


# ---- exponential backoff --------------------------------------------------

def test_backoff_doubles_each_idle_cycle():
    # brisk_sweep_len=0 isolates the raw exponential math (no brisk-first-pass
    # window): the delay doubles from the very first idle cycle.
    ctrl, rec = make_controller(base_delay=2.0, brisk_sweep_len=0)
    expected = [4.0, 8.0, 16.0, 32.0]  # after 1,2,3,4 idle cycles
    delays = []
    for _ in range(4):
        ctrl.step()  # nothing seen -> idle_cycles increments
        delays.append(ctrl.delay)
    assert delays == expected


def test_backoff_starts_at_base_before_any_idle():
    ctrl, _ = make_controller(base_delay=2.0)
    assert ctrl.idle_cycles == 0
    assert ctrl.delay == pytest.approx(2.0)


def test_backoff_caps_at_one_day():
    # brisk_sweep_len=0 isolates the raw cap arithmetic from the brisk window.
    ctrl, _ = make_controller(base_delay=2.0, brisk_sweep_len=0)
    ctrl.idle_cycles = 100  # absurdly long quiet streak
    assert ctrl.delay == ONE_DAY_S
    # And it reaches the cap by ~16 idle cycles with base 2.0.
    ctrl.idle_cycles = 16
    assert ctrl.delay == ONE_DAY_S


def test_backoff_resets_to_base_on_detection():
    det = FakeDetection("person", 0.9)
    # brisk_sweep_len=0 so the 3 idle cycles already grow the delay past base,
    # isolating the reset-on-detection behaviour from the brisk-pass window.
    ctrl, rec = make_controller(frames=[[], [], [], [det]], brisk_sweep_len=0)
    for _ in range(3):
        ctrl.step()
    assert ctrl.idle_cycles == 3
    assert ctrl.delay > ctrl.base_delay
    ctrl.step()  # detection
    assert ctrl.idle_cycles == 0
    assert ctrl.delay == pytest.approx(ctrl.base_delay)


# ---- M86.3: brisk first sweep pass before backoff grows -------------------

def test_first_full_sweep_pass_stays_at_brisk_cadence():
    """A FRESH engage must run a COMPLETE sweep pass (every position visited
    once) at the brisk base cadence BEFORE the inter-move backoff grows.

    The default brisk window == len(sweep_plan), so for the first full pass the
    delay stays pinned at base_delay even though idle_cycles is climbing."""
    ctrl, rec = make_controller(base_delay=2.0)  # default brisk_sweep_len
    n = len(ctrl.sweep_plan)
    assert ctrl.brisk_sweep_len == n
    delays = []
    for _ in range(n):
        ctrl.step()  # nothing seen each cycle
        delays.append(ctrl.delay)
    # Whole first pass at base cadence — the operator actually sees one sweep.
    assert delays == [pytest.approx(2.0)] * n
    # Every sweep position was visited exactly once during that pass.
    assert [p[0] for p in rec.pans] == [pos[0] for pos in ctrl.sweep_plan]


def test_backoff_starts_growing_only_after_a_full_idle_pass():
    """Once the brisk pass has completed, a sustained idle ramps the delay
    toward the daily cap (the relaxed long-idle state is preserved)."""
    ctrl, rec = make_controller(base_delay=2.0)
    n = len(ctrl.sweep_plan)
    # Run exactly the brisk pass: still at base.
    for _ in range(n):
        ctrl.step()
    assert ctrl.delay == pytest.approx(2.0)
    # The very next idle cycle is the first to grow the exponent (idle=n+1 ->
    # exp=1 -> 2*2 = 4.0), and it keeps doubling from there.
    ctrl.step()
    assert ctrl.delay == pytest.approx(4.0)
    ctrl.step()
    assert ctrl.delay == pytest.approx(8.0)


def test_brisk_pass_resets_after_detection_so_next_engage_is_brisk_again():
    """A detection resets idle_cycles to 0, so the patrol runs a fresh brisk
    full pass again afterwards rather than staying relaxed."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(base_delay=2.0)
    n = len(ctrl.sweep_plan)
    # Idle well past the brisk window so the delay has grown.
    for _ in range(n + 3):
        ctrl.step()
    assert ctrl.delay > ctrl.base_delay
    # A detection resets the schedule...
    ctrl._on_detection([det])
    assert ctrl.idle_cycles == 0
    assert ctrl.delay == pytest.approx(2.0)
    # ...and the next detection-free cycle is brisk again (still inside window).
    ctrl.tracking = False  # leave tracking so we sweep
    ctrl.step()
    assert ctrl.delay == pytest.approx(2.0)


def test_brisk_window_eventually_reaches_daily_cap():
    """The once/day asymptote is preserved: ~16 cycles after the brisk pass the
    delay is pinned at ONE_DAY_S."""
    ctrl, _ = make_controller(base_delay=2.0)
    n = len(ctrl.sweep_plan)
    # brisk window (n) + 16 growth cycles reaches the cap.
    ctrl.idle_cycles = n + 16
    assert ctrl.delay == ONE_DAY_S
    # A huge idle streak is still capped (no overflow).
    ctrl.idle_cycles = n + 1000
    assert ctrl.delay == ONE_DAY_S


def test_brisk_sweep_len_defaults_to_plan_length_and_clamps_negative():
    """brisk_sweep_len resolves to len(sweep_plan) by default; a negative value
    clamps to 0 (raw backoff)."""
    ctrl, _ = make_controller()
    assert ctrl.brisk_sweep_len == len(ctrl.sweep_plan)
    ctrl_neg, _ = make_controller(brisk_sweep_len=-5)
    assert ctrl_neg.brisk_sweep_len == 0


def test_commanded_body_yaw_sequence_follows_sweep_plan_not_constant():
    """M86.3 — the commanded body_yaw across step() calls must follow the sweep
    plan (left…right…back), NOT stay constant. This is the controller-side
    guarantee that the patrol is actually asking the base to pan."""
    ctrl, rec = make_controller()
    plan = ctrl.sweep_plan
    for _ in range(len(plan)):
        ctrl.step()  # nothing seen -> pure sweep
    commanded = [p[0] for p in rec.pans]
    assert commanded == [pos[0] for pos in plan]
    # Sanity: the plan is genuinely non-constant (it pans both ways).
    assert len(set(commanded)) > 1
    assert max(commanded) > 0 and min(commanded) < 0


# ---- sigh / idle expression ----------------------------------------------

def test_sigh_fires_on_nth_idle_cycle():
    ctrl, rec = make_controller(sigh_every=3)
    for _ in range(3):
        ctrl.step()  # all empty
    assert rec.primitives == [ctrl.idle_primitive]


def test_sigh_does_not_fire_when_something_detected():
    det = FakeDetection("person", 0.9)
    # Cycle 3 would be the sigh cycle, but it's a detection instead.
    ctrl, rec = make_controller(frames=[[], [], [det]], sigh_every=3)
    for _ in range(3):
        ctrl.step()
    # No idle primitive: the 3rd cycle saw something, so idle reset to 0.
    assert rec.primitives == []
    assert ctrl.tracking is True


def test_sigh_uses_injected_primitive_name():
    ctrl, rec = make_controller(sigh_every=2, idle_primitive="watchful_calm")
    ctrl.step()
    ctrl.step()
    assert rec.primitives == ["watchful_calm"]


def test_sigh_fires_again_every_n_cycles():
    ctrl, rec = make_controller(sigh_every=2)
    for _ in range(4):
        ctrl.step()
    assert rec.primitives == [ctrl.idle_primitive, ctrl.idle_primitive]


# ---- tracking persistence + drop-back ------------------------------------

def test_tracking_keeps_tracking_while_present():
    det = FakeDetection("person", 0.9)
    # detect call 0: acquire; calls 1,2: still there.
    ctrl, rec = make_controller(frames=[[det], [det], [det]])
    ctrl.step()  # acquire
    ctrl.step()  # tracking cycle 1
    ctrl.step()  # tracking cycle 2
    assert ctrl.tracking is True
    # track() called once on acquire + once per tracking cycle.
    assert len(rec.tracks) == 3


def test_tracking_does_not_pan_or_advance_sweep():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det], [det]])
    ctrl.step()  # acquire (pans once to lock on)
    pans_after_acquire = len(rec.pans)
    pos = ctrl.current_position
    ctrl.step()  # tracking cycle — should NOT pan-sweep
    assert len(rec.pans) == pans_after_acquire
    assert ctrl.current_position == pos


def test_tracking_drops_back_to_sweep_after_k_gone_cycles():
    det = FakeDetection("person", 0.9)
    # acquire, then gone for K=3 cycles.
    ctrl, rec = make_controller(
        frames=[[det], [], [], []], track_lost_k=3
    )
    ctrl.step()  # acquire
    assert ctrl.tracking is True
    ctrl.step()  # gone 1
    assert ctrl.tracking is True
    ctrl.step()  # gone 2
    assert ctrl.tracking is True
    ctrl.step()  # gone 3 -> drop back
    assert ctrl.tracking is False


def test_tracking_lost_counter_resets_when_item_reappears():
    det = FakeDetection("person", 0.9)
    # acquire, gone, gone, BACK, gone, gone -> still tracking (reset broke streak)
    ctrl, rec = make_controller(
        frames=[[det], [], [], [det], [], []], track_lost_k=3
    )
    for _ in range(6):
        ctrl.step()
    assert ctrl.tracking is True


def test_tracking_matches_only_the_tracked_label():
    person = FakeDetection("person", 0.9)
    cat = FakeDetection("cat", 0.99)
    # Acquire person; next frame has only a (higher-scoring) cat -> a miss.
    ctrl, rec = make_controller(
        frames=[[person], [cat], [cat], [cat]], track_lost_k=3
    )
    ctrl.step()  # acquire person
    ctrl.step()  # only cat -> miss 1
    ctrl.step()  # miss 2
    ctrl.step()  # miss 3 -> drop back
    assert ctrl.tracking is False
    # We never tracked the cat.
    assert all(t.label == "person" for t in rec.tracks)


def test_returns_to_sweep_position_after_dropping_tracking():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det], [], []], track_lost_k=2)
    start = ctrl.current_position
    ctrl.step()  # acquire (no advance)
    ctrl.step()  # gone 1
    ctrl.step()  # gone 2 -> drop
    assert ctrl.tracking is False
    # Next step resumes sweeping from where we were.
    assert ctrl.current_position == start
    ctrl.step()
    assert ctrl.current_position != start  # advanced after a clean sweep cycle


# ---- guards ---------------------------------------------------------------

def test_empty_sweep_plan_rejected():
    with pytest.raises(ValueError):
        make_controller(sweep_plan=[])


def test_bad_sigh_every_rejected():
    with pytest.raises(ValueError):
        make_controller(sigh_every=0)
