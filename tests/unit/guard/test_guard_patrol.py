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
    # Field name is `confidence` to MIRROR guard.vision.Detection exactly. It
    # used to be `score`, which diverged from the real object and let every
    # patrol test pass while production raised AttributeError on each detection
    # (no announce, no track). test_fakedetection_matches_real_detection_contract
    # below pins the two together so the divergence can't return.
    label: str
    confidence: float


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
        self.emotions: list[str] = []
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

    def play_emotion(self, name):
        self.emotions.append(name)

    def sleep(self, secs):
        self.sleeps.append(secs)
        self._t += secs

    def now(self):
        return self._t


def make_controller(frames=None, **kw) -> tuple[PatrolController, Recorder]:
    rec = Recorder(frames)
    # Deterministic chooser by default (always the first option) so alert text +
    # emotion selection are predictable in tests; a test that cares about the
    # random spread injects its own `choose`. Emotion sink wired so detections
    # exercise the lock-on emotion path.
    kw.setdefault("choose", lambda seq: seq[0])
    kw.setdefault("play_emotion", rec.play_emotion)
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
    assert rec.announces  # an intruder alert was spoken (text is randomized)
    assert rec.tracks == [det]


def test_detection_tracks_best_scoring_item():
    a = FakeDetection("cat", 0.4)
    b = FakeDetection("person", 0.95)
    ctrl, rec = make_controller(frames=[[a, b]])
    ctrl.step()
    assert rec.tracks == [b]  # highest-confidence item is the one tracked
    assert rec.announces      # and an alert was spoken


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


def test_tracking_keeps_lock_when_person_becomes_face():
    """Haar face / body is the same person track (issue #40 / Q on #137)."""
    person = FakeDetection("person", 0.9)
    face = FakeDetection("face", 0.8)
    ctrl, rec = make_controller(
        frames=[[person], [face], [face]], track_lost_k=3
    )
    ctrl.step()
    assert ctrl.tracking is True
    ctrl.step()
    ctrl.step()
    assert ctrl.tracking is True
    assert [t.label for t in rec.tracks] == ["person", "face", "face"]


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


# ---- time-based track-lost timeout + return announce ----------------------

def test_tracking_lost_uses_time_based_timeout():
    """With track_lost_timeout_s set, tracking holds until that many SECONDS
    without a match (not a fixed miss count)."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], track_lost_timeout_s=60.0)
    ctrl.step()                       # acquire -> tracking
    assert ctrl.tracking is True
    t0 = ctrl._last_match_t
    rec._t = t0 + 30                  # 30 s of misses < 60 -> still tracking
    ctrl.step()
    assert ctrl.tracking is True
    rec._t = t0 + 61                  # past 60 s -> give up
    ctrl.step()
    assert ctrl.tracking is False


def test_tracking_time_based_resets_on_reappearance():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det], [], [det]], track_lost_timeout_s=60.0)
    ctrl.step()                       # acquire (frame 0)
    t0 = ctrl._last_match_t
    rec._t = t0 + 50
    ctrl.step()                       # miss (frame 1) -> 50 < 60, still tracking
    assert ctrl.tracking is True
    ctrl.step()                       # person back (frame 2) -> clock resets
    assert ctrl.tracking is True
    assert ctrl._last_match_t == t0 + 50
    rec._t = t0 + 50 + 61             # 61 s since the reappearance
    ctrl.step()
    assert ctrl.tracking is False


def test_track_return_announce_fires_on_exit():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], track_lost_timeout_s=10.0,
        track_return_announce="All clear. Returning to patrol.")
    ctrl.step()                       # acquire -> "I see a person."
    t0 = ctrl._last_match_t
    n = len(rec.announces)
    rec._t = t0 + 11
    ctrl.step()                       # past timeout -> exit -> return announce
    assert ctrl.tracking is False
    assert rec.announces[-1] == "All clear. Returning to patrol."
    assert len(rec.announces) == n + 1


def test_no_return_announce_by_default():
    """Default (cycle-based, no track_return_announce): exit is silent."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], track_lost_k=1)
    ctrl.step()                       # acquire
    ctrl.step()                       # 1 miss >= track_lost_k=1 -> exit, silent
    assert ctrl.tracking is False
    assert all("Returning" not in a for a in rec.announces)


# ---- intruder alert: random phrase + emotion ------------------------------

def test_best_picks_highest_confidence():
    """Regression for the .score/.confidence bug: _best ranks on `confidence`."""
    low = FakeDetection("dog", 0.2)
    high = FakeDetection("person", 0.88)
    ctrl, rec = make_controller(frames=[[low, high]])
    ctrl.step()
    assert rec.tracks == [high]


def test_alert_text_fills_label_from_best_detection():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], alert_phrases=["Halt — a {label} approaches."])
    ctrl.step()
    assert rec.announces[0] == "Halt — a person approaches."


def test_alert_phrase_is_selected_via_choose():
    """`choose` drives which phrase is spoken (here: the 2nd in the pool)."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]],
        alert_phrases=["first {label}", "second {label}", "third {label}"],
        choose=lambda seq: seq[1],
    )
    ctrl.step()
    assert rec.announces[0] == "second person"


def test_phrase_without_placeholder_is_spoken_verbatim():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], alert_phrases=["Intruder detected. Red alert."])
    ctrl.step()
    assert rec.announces[0] == "Intruder detected. Red alert."


def test_alert_text_uses_vision_spoken_line():
    """Deep-pass spoken line (weapon / 2+ people) wins over the phrase pool."""
    det = FakeDetection("person", 0.9)
    spoken = "Two people entered without permission, calling for backup."

    def _deep(dets):
        return {"labels": ["person", "multiple_people"], "spoken": spoken}

    ctrl, rec = make_controller(
        frames=[[det]],
        alert_phrases=["Halt — a {label} approaches."],
        deep_pass=_deep,
        deep_pass_per_sweep=3,
    )
    ctrl.step()
    assert rec.announces[0] == spoken


def test_alert_text_composes_from_verdict_labels_when_spoken_empty():
    det = FakeDetection("person", 0.9)

    def _deep(dets):
        return {"labels": ["person", "holding_weapon"], "spoken": ""}

    ctrl, rec = make_controller(
        frames=[[det]],
        alert_phrases=["generic {label}"],
        deep_pass=_deep,
        deep_pass_per_sweep=3,
    )
    ctrl.step()
    assert "weapon" in rec.announces[0].lower()


def test_on_detection_plays_a_random_alert_emotion():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], alert_emotions=["fear1", "surprised1"])
    ctrl.step()                       # choose=first -> "fear1"
    assert rec.emotions == ["fear1"]


def test_emotion_failure_does_not_wedge_the_patrol():
    """A throwing play_emotion must not stop the lock-on (best-effort flourish)."""
    def boom(_name):
        raise RuntimeError("emotion backend down")
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], play_emotion=boom)
    ctrl.step()
    assert ctrl.tracking is True      # still locked on despite the emotion error
    assert rec.tracks == [det]
    assert rec.announces              # alert still spoken


def test_announce_failure_does_not_break_lockon():
    """A throwing announce must not skip the tracking-state transition — else
    the once-per-lock-on debounce is defeated and the next step re-fires."""
    def boom(_text):
        raise RuntimeError("tts backend down")
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]])
    ctrl.announce = boom           # make_controller hardcodes announce; override
    ctrl.step()
    assert ctrl.tracking is True          # locked on despite announce error
    assert ctrl._tracked_label == "person"
    assert rec.tracks == [det]            # track still happened


def test_track_failure_does_not_break_lockon():
    """A throwing track must still leave the controller in the tracking state
    (track re-runs every step, so the initial failure self-heals)."""
    def boom(_det):
        raise RuntimeError("motor track failed")
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]])
    ctrl.track = boom              # make_controller hardcodes track; override
    ctrl.step()
    assert ctrl.tracking is True          # state set despite track error
    assert ctrl._tracked_label == "person"
    assert rec.announces                  # alert still spoken first


def test_no_emotion_when_none_injected():
    """play_emotion=None (e.g. a minimal harness) -> no emotion, no error."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], play_emotion=None)
    ctrl.step()
    assert ctrl.tracking is True
    assert rec.emotions == []


# ---- operator controls ----------------------------------------------------

def test_actual_pause_is_the_base_delay():
    """The configured pause IS the base inter-move cadence (no add-on): a fresh
    engage sleeps exactly base_delay between pans."""
    ctrl, _ = make_controller(base_delay=60.0)
    assert ctrl.delay == pytest.approx(60.0)


def test_express_order_sequential_cycles_through_pool():
    """``express_order='sequential'`` rotates through the eligible emotions in
    order across lock-ons (not random), wrapping at the end."""
    pool = ["fear1", "surprised1", "irritated1"]
    det = FakeDetection("person", 0.9)
    seen = []
    for i in range(5):
        ctrl, rec = make_controller(
            frames=[[det]], alert_emotions=pool, express_order="sequential")
        ctrl._emotion_seq = i          # simulate the persisted cursor advancing
        ctrl.step()
        seen.append(rec.emotions[0])
    assert seen == ["fear1", "surprised1", "irritated1", "fear1", "surprised1"]


def test_express_order_sequential_advances_cursor_within_one_controller():
    """A single controller seeing repeated detections cycles the pool in order."""
    pool = ["fear1", "surprised1"]
    # Detection on every other frame so the controller leaves+re-enters tracking
    # (each lock-on plays one emotion). Simpler: drive _play_alert_emotion via
    # repeated _on_detection-style steps by re-seeding frames.
    _det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(express_order="sequential", alert_emotions=pool)
    # Call the lock-on path directly three times.
    for _ in range(3):
        ctrl._play_alert_emotion()
    assert rec.emotions == ["fear1", "surprised1", "fear1"]


def test_express_order_random_uses_choose():
    """Default order = random -> uses the injected chooser (first option here)."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], alert_emotions=["a", "b"], express_order="random")
    ctrl.step()
    assert rec.emotions == ["a"]       # choose=first


def test_express_off_suppresses_emotion_but_still_announces_and_tracks():
    """With ``express_on_detection=False`` a lock-on still announces + tracks the
    person, but plays NO expressive alert emotion/dance."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        frames=[[det]], alert_emotions=["fear1"], express_on_detection=False)
    ctrl.step()
    assert ctrl.tracking is True
    assert rec.tracks == [det]
    assert rec.announces              # alert still spoken
    assert rec.emotions == []         # but no expressive flourish


def test_express_on_by_default_plays_emotion():
    """Default (express_on_detection unset) keeps the expressive burst."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], alert_emotions=["fear1"])
    ctrl.step()
    assert rec.emotions == ["fear1"]


def test_stand_up_straight_centres_at_centre_position():
    """At the centre sweep position, stand-up-straight calls center_to_neutral
    INSTEAD of a plain pan; every non-centre position still pans normally."""
    centred = []
    ctrl, rec = make_controller(
        stand_up_straight=True,
        center_to_neutral=lambda: centred.append(True),
    )
    plan = ctrl.sweep_plan
    n_center = sum(1 for (yaw, _h) in plan if abs(yaw) < 1e-9)
    n_noncenter = len(plan) - n_center
    for _ in range(len(plan)):
        ctrl.step()
    # center_to_neutral fired once per centre position; pan_to for the rest.
    assert len(centred) == n_center
    assert len(rec.pans) == n_noncenter
    # No centre yaw was ever issued via the plain pan path.
    assert all(abs(yaw) > 1e-9 for (yaw, _h, _d) in rec.pans)


def test_stand_up_straight_off_pans_through_centre():
    """Default (off) pans to EVERY position including centre — unchanged."""
    centred = []
    ctrl, rec = make_controller(center_to_neutral=lambda: centred.append(True))
    plan = ctrl.sweep_plan
    for _ in range(len(plan)):
        ctrl.step()
    assert centred == []
    assert [p[0] for p in rec.pans] == [pos[0] for pos in plan]


def test_stand_up_straight_noop_without_injection():
    """stand_up_straight on but no center_to_neutral injected -> falls back to a
    normal pan (best-effort; never crashes)."""
    ctrl, rec = make_controller(stand_up_straight=True)  # no center_to_neutral
    plan = ctrl.sweep_plan
    for _ in range(len(plan)):
        ctrl.step()
    assert [p[0] for p in rec.pans] == [pos[0] for pos in plan]


def test_fakedetection_matches_real_detection_contract():
    """The fake + the patrol's Detection Protocol MUST expose the same ranking
    attribute the REAL guard.vision.Detection does. This is the guard against
    the .score/.confidence divergence that silently suppressed every announce."""
    import dataclasses
    from reachy_subconscious_expression_app.guard.vision import (
        Detection as RealDetection,
    )
    real = {f.name for f in dataclasses.fields(RealDetection)}
    assert {"label", "confidence"} <= real, real
    fake = {f.name for f in dataclasses.fields(FakeDetection)}
    assert {"label", "confidence"} <= fake
    assert "score" not in fake          # the diverging name must not return


def test_sleep_after_step_short_while_tracking():
    """Lock-on must not inherit pan_interval (often 60s) as the re-look wait."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(frames=[[det]], base_delay=60.0, track_poll_s=2.0)
    ctrl.step()  # lock on
    assert ctrl.tracking is True
    assert ctrl.sleep_after_step() == pytest.approx(2.0)
    assert ctrl.delay == pytest.approx(60.0)  # backoff still reports base
    ctrl.tracking = False
    assert ctrl.sleep_after_step() == pytest.approx(60.0)


def test_track_max_resumes_sweep_even_if_person_still_visible():
    """A person who stays in frame must not freeze the sweep forever."""
    det = FakeDetection("person", 0.9)
    # Always "see" person every detect; track_max_s=5 forces resume.
    ctrl, rec = make_controller(
        frames=[[det]] * 20,
        track_max_s=5.0,
        track_lost_timeout_s=180.0,
        track_poll_s=1.0,
        base_delay=1.0,
    )
    ctrl.step()  # enter tracking (settles 2s → clock ~2)
    assert ctrl.tracking is True
    started = ctrl._track_started_t
    # Advance clock past max while still matching every frame
    rec._t = started + 5.0
    ctrl.step()
    assert ctrl.tracking is False


def test_on_lock_on_fires_once_per_detection_lock():
    det = FakeDetection("person", 0.9)
    hits = []
    ctrl, rec = make_controller(
        frames=[[det], [det]],
        on_lock_on=lambda dets: hits.append(list(dets)),
    )
    ctrl.step()  # sweep → lock-on
    assert len(hits) == 1
    ctrl.step()  # still tracking — no second lock-on
    assert len(hits) == 1
