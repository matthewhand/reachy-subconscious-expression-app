"""Unit tests for M103 guard burst-capture during a detection/alarm.

The burst fires on the SAME lock-on trigger as the M98 light alarm: on a
sweep->tracking detection, capture a frame every ``REACHY_GUARD_BURST_INTERVAL_S``
for up to ``REACHY_GUARD_BURST_MAX_S``, each saved via the existing gallery
capture path AND annotated with the triggering detection's labels so M100's
detection-aware retention KEEPS them.

Everything is mocked + injected — no robot, no real threads where the burst
body is exercised, an injected clock + sleeper (no real sleeps), and no
camera/HA. The daemon-thread spawn wrapper (``trigger_burst_capture``) is tested
separately by joining the spawned thread; its body runs the same injected-clock
``run_burst_capture`` so it stays fast and deterministic. The controller hook is
driven one ``step()`` at a time exactly as the guardian would, asserting the
burst fires once per lock-on and never disturbs the existing
alert/emotion/M98-alarm/track calls.
"""

from __future__ import annotations

from dataclasses import dataclass

import pytest

from reachy_subconscious_expression_app.guard import patrol as patrol_mod
from reachy_subconscious_expression_app.guard.patrol import (
    PatrolController,
    burst_capture_enabled,
    run_burst_capture,
    trigger_burst_capture,
)


# ---- fakes ----------------------------------------------------------------


@dataclass
class FakeDetection:
    # `confidence` to MIRROR guard.vision.Detection (cf. test_guard_patrol).
    label: str
    confidence: float


class FakeClock:
    """Injected monotonic clock + sleeper. ``sleep`` advances the clock by the
    napped amount and records it, so a burst over an injected timeline runs
    instantly and deterministically (no real sleeps)."""

    def __init__(self) -> None:
        self.t = 0.0
        self.naps: list[float] = []

    def now(self) -> float:
        return self.t

    def sleep(self, secs: float) -> None:
        self.naps.append(secs)
        self.t += secs


class CaptureRecorder:
    """Records each burst capture-and-annotate call: how many frames, and the
    detection labels each frame was annotated with."""

    def __init__(self) -> None:
        self.calls = 0
        self.annotated_labels: list[list[str]] = []

    def __call__(self, detections) -> None:
        self.calls += 1
        self.annotated_labels.append([d.label for d in detections])


# ---- run_burst_capture: cadence, count, annotation ------------------------


def test_burst_captures_n_frames_at_the_interval_over_the_duration():
    """At interval 1.0s over a 5.0s cap the burst fires at t=0,1,2,3,4 -> 5
    frames (the next would be at t=5.0 == cap, excluded)."""
    rec = CaptureRecorder()
    clk = FakeClock()
    det = FakeDetection("person", 0.9)
    n = run_burst_capture(
        rec, [det],
        clock=clk.now, sleep=clk.sleep, interval_s=1.0, max_s=5.0,
    )
    assert n == 5
    assert rec.calls == 5
    # No real sleeps — every nap is the injected interval (one fewer than the
    # frame count: the final frame isn't followed by a nap).
    assert clk.naps == [1.0, 1.0, 1.0, 1.0]


def test_burst_first_frame_fires_immediately():
    """Even a sub-interval window records at least the first frame (captured
    BEFORE the first nap), so a short burst is never empty."""
    rec = CaptureRecorder()
    clk = FakeClock()
    det = FakeDetection("person", 0.9)
    # cap < interval: only the immediate first capture fits.
    n = run_burst_capture(
        rec, [det],
        clock=clk.now, sleep=clk.sleep, interval_s=10.0, max_s=1.0,
    )
    assert n == 1
    assert rec.calls == 1
    assert clk.naps == []  # never paid the interval — cap reached first


def test_each_burst_frame_annotated_with_triggering_detection_labels():
    """Every burst frame is annotated with the LOCK-ON detection's labels so the
    frame carries a detection (-> M100 detection-aware retention keeps it)."""
    rec = CaptureRecorder()
    clk = FakeClock()
    dets = [FakeDetection("person", 0.9), FakeDetection("dog", 0.6)]
    run_burst_capture(
        rec, dets,
        clock=clk.now, sleep=clk.sleep, interval_s=1.0, max_s=3.0,
    )
    assert rec.calls == 3
    # Each frame carried BOTH triggering labels — so retention treats every
    # burst frame as a detected frame, not an evictable empty one.
    for labels in rec.annotated_labels:
        assert labels == ["person", "dog"]


def test_burst_bounded_by_max_duration():
    """The burst stops at the duration cap regardless of how long the event
    lasts — it can't grow unbounded and fill tmpfs."""
    rec = CaptureRecorder()
    clk = FakeClock()
    det = FakeDetection("person", 0.9)
    # 30s cap at 1.5s interval -> 20 frames (t=0,1.5,...,28.5; next is 30.0==cap).
    n = run_burst_capture(
        rec, [det],
        clock=clk.now, sleep=clk.sleep, interval_s=1.5, max_s=30.0,
    )
    assert n == 20
    assert clk.now() < 30.0 + 1.5  # never overshoots the cap by more than a step


def test_burst_stops_early_when_should_continue_goes_false():
    """A guard disengage / sleep / e-stop mid-burst ends it promptly: the gate is
    polled before each frame and before paying each interval."""
    rec = CaptureRecorder()
    clk = FakeClock()
    det = FakeDetection("person", 0.9)
    # Allow exactly 2 frames, then the gate flips False.
    state = {"allow": 3}

    def cont() -> bool:
        state["allow"] -= 1
        return state["allow"] >= 0

    n = run_burst_capture(
        rec, [det],
        should_continue=cont,
        clock=clk.now, sleep=clk.sleep, interval_s=1.0, max_s=999.0,
    )
    # Gate checked at: top (allow 3->2 True), post-frame (2->1 True), top
    # (1->0 True), post-frame (0->-1 False). -> 2 frames, then stop well before
    # the 999s cap.
    assert n == 2
    assert clk.now() < 999.0


def test_burst_capture_error_does_not_wedge_the_burst():
    """A capture error on one frame is swallowed (best-effort) and the burst
    keeps going / returns cleanly — it can NEVER wedge the daemon thread."""
    clk = FakeClock()
    det = FakeDetection("person", 0.9)
    calls = {"n": 0}

    def boom(detections) -> None:
        calls["n"] += 1
        raise RuntimeError("camera/gallery exploded")

    # Must not raise; the loop tolerates every frame failing.
    n = run_burst_capture(
        boom, [det],
        clock=clk.now, sleep=clk.sleep, interval_s=1.0, max_s=3.0,
    )
    # Frames that raised aren't counted as captured, but the loop ran to the cap.
    assert n == 0
    assert calls["n"] == 3


# ---- flag gating ----------------------------------------------------------


def test_burst_capture_enabled_default_on(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_BURST_CAPTURE", raising=False)
    assert burst_capture_enabled() is True


@pytest.mark.parametrize("val", ["0", "false", "no", "off", "OFF", "False"])
def test_burst_capture_flag_off_values(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_BURST_CAPTURE", val)
    assert burst_capture_enabled() is False


@pytest.mark.parametrize("val", ["1", "true", "yes", "on", ""])
def test_burst_capture_flag_on_values(monkeypatch, val):
    monkeypatch.setenv("REACHY_GUARD_BURST_CAPTURE", val)
    assert burst_capture_enabled() is True


def test_env_interval_and_max_overrides(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_BURST_INTERVAL_S", "0.5")
    monkeypatch.setenv("REACHY_GUARD_BURST_MAX_S", "12")
    assert patrol_mod._burst_interval_s() == 0.5
    assert patrol_mod._burst_max_s() == 12.0


@pytest.mark.parametrize("bad", ["", "abc", "-3", "0"])
def test_env_interval_falls_back_on_bad_values(monkeypatch, bad):
    monkeypatch.setenv("REACHY_GUARD_BURST_INTERVAL_S", bad)
    assert patrol_mod._burst_interval_s() == patrol_mod.BURST_INTERVAL_S_DEFAULT


@pytest.mark.parametrize("bad", ["", "abc", "-3", "0"])
def test_env_max_falls_back_on_bad_values(monkeypatch, bad):
    monkeypatch.setenv("REACHY_GUARD_BURST_MAX_S", bad)
    assert patrol_mod._burst_max_s() == patrol_mod.BURST_MAX_S_DEFAULT


# ---- trigger_burst_capture: daemon-thread spawn ---------------------------


def test_trigger_spawns_daemon_thread_and_runs_burst(monkeypatch):
    """Flag ON -> spawns a daemon thread that runs the burst. We join it so the
    test is deterministic; its body uses the env-default cadence but a tiny cap
    so it finishes immediately."""
    monkeypatch.setenv("REACHY_GUARD_BURST_CAPTURE", "1")
    monkeypatch.setenv("REACHY_GUARD_BURST_INTERVAL_S", "10")
    monkeypatch.setenv("REACHY_GUARD_BURST_MAX_S", "0.01")  # ~one immediate frame
    rec = CaptureRecorder()
    det = FakeDetection("person", 0.9)
    t = trigger_burst_capture(rec, [det])
    assert t is not None
    assert t.daemon is True
    t.join(timeout=5.0)
    assert not t.is_alive()
    assert rec.calls >= 1
    assert rec.annotated_labels[0] == ["person"]


def test_trigger_is_noop_when_flag_off(monkeypatch):
    """Flag OFF -> no thread spawned, no capture (single-capture behaviour
    unchanged)."""
    monkeypatch.setenv("REACHY_GUARD_BURST_CAPTURE", "off")
    rec = CaptureRecorder()
    det = FakeDetection("person", 0.9)
    t = trigger_burst_capture(rec, [det])
    assert t is None
    assert rec.calls == 0


# ---- controller hook: once per lock-on, no disturbance --------------------


class HookRecorder:
    """Records the controller's injected side effects so a lock-on can be
    asserted to fire the burst ONCE alongside the unchanged
    announce/emotion/alarm/track calls."""

    def __init__(self, frames):
        self.frames = list(frames)
        self._i = 0
        self.announces: list[str] = []
        self.tracks: list[FakeDetection] = []
        self.emotions: list[str] = []
        self.alarm_fires = 0
        self.burst_fires = 0
        self.burst_dets: list[list[str]] = []
        self._t = 0.0

    def pan_to(self, yaw, head, dur):
        pass

    def capture_frame(self):
        return object()

    def detect(self, frame):
        i = self._i
        self._i += 1
        return self.frames[i] if i < len(self.frames) else []

    def announce(self, text):
        self.announces.append(text)

    def track(self, det):
        self.tracks.append(det)

    def play_primitive(self, name):
        pass

    def play_emotion(self, name):
        self.emotions.append(name)

    def trigger_light_alarm(self):
        self.alarm_fires += 1

    def start_burst_capture(self, detections):
        self.burst_fires += 1
        self.burst_dets.append([d.label for d in detections])

    def sleep(self, secs):
        self._t += secs

    def now(self):
        return self._t


def make_controller(frames, **kw):
    rec = HookRecorder(frames)
    kw.setdefault("choose", lambda seq: seq[0])
    # Stay in tracking across the burst window by default so a multi-frame
    # detection is one lock-on; a test that wants the patrol to stand down sets
    # its own track_lost_k.
    kw.setdefault("track_lost_k", 99)
    ctrl = PatrolController(
        pan_to=rec.pan_to, capture_frame=rec.capture_frame, detect=rec.detect,
        announce=rec.announce, track=rec.track, play_primitive=rec.play_primitive,
        play_emotion=rec.play_emotion, sleep=rec.sleep, now=rec.now,
        **kw,
    )
    return ctrl, rec


def test_lock_on_fires_burst_with_the_triggering_detections():
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        [[det]], start_burst_capture=lambda d: rec.start_burst_capture(d))
    ctrl.step()  # sweep -> detection -> lock-on
    assert rec.burst_fires == 1
    assert rec.burst_dets == [["person"]]


def test_burst_debounced_one_per_lock_on():
    """Detected on the first frame then present for several more tracking frames
    (same person in view) — the burst must fire ONCE, mirroring M98's
    once-per-lock-on debounce."""
    det = FakeDetection("person", 0.9)
    frames = [[det], [det], [det], [det]]
    ctrl, rec = make_controller(
        frames, start_burst_capture=lambda d: rec.start_burst_capture(d))
    for _ in range(len(frames)):
        ctrl.step()
    assert rec.burst_fires == 1   # one burst for the whole detection
    assert len(rec.tracks) == 4   # but tracking kept following every frame


def test_burst_refires_on_a_fresh_lock_on_after_standing_down():
    """A new detection after the patrol drops back to sweeping is a NEW lock-on
    -> a NEW burst (one per lock-on, not one ever)."""
    det = FakeDetection("person", 0.9)
    # lock-on, lost (k=1 here), then re-detect -> second lock-on.
    frames = [[det], [], [det]]
    ctrl, rec = make_controller(
        frames, track_lost_k=1,
        start_burst_capture=lambda d: rec.start_burst_capture(d))
    for _ in range(len(frames)):
        ctrl.step()
    assert rec.burst_fires == 2


def test_no_burst_sink_means_single_capture_behaviour_unchanged():
    """start_burst_capture left None (default + flag-off case): no burst, and the
    alert + expression + track all happen exactly as before."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller([[det]])
    ctrl.step()
    assert rec.burst_fires == 0
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.tracks == [det]
    assert ctrl.tracking is True


def test_burst_trigger_failure_does_not_wedge_patrol_or_disturb_alarm():
    """A throwing burst sink is swallowed and the lock-on still completes — the
    announce, emotion, M98 alarm and head-track all fire unchanged."""
    det = FakeDetection("person", 0.9)

    def boom(detections):
        raise RuntimeError("burst spawn exploded")

    ctrl, rec = make_controller(
        [[det]],
        start_burst_capture=boom,
        trigger_light_alarm=lambda: rec.trigger_light_alarm(),
    )
    ctrl.step()  # must NOT raise
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.alarm_fires == 1     # M98 alarm undisturbed
    assert rec.tracks == [det]
    assert ctrl.tracking is True


def test_burst_fires_alongside_alarm_alert_and_expression():
    """The burst fires in addition to (never instead of) the existing lock-on
    side effects."""
    det = FakeDetection("person", 0.9)
    ctrl, rec = make_controller(
        [[det]],
        start_burst_capture=lambda d: rec.start_burst_capture(d),
        trigger_light_alarm=lambda: rec.trigger_light_alarm(),
    )
    ctrl.step()
    assert rec.burst_fires == 1
    assert rec.alarm_fires == 1
    assert len(rec.announces) == 1
    assert len(rec.emotions) == 1
    assert rec.tracks == [det]
