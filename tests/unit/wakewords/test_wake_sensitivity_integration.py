"""Integration tests for M89 — the sleep→wake sensitivity curve wired into
the live wake path (``WakeWordListener._loop`` + the guardian sleep/wake hooks).

The unit-level curve maths live in ``tests/test_wake_sensitivity.py``; this
file proves the *wiring*: that engaging the curve (``on_sleep``) actually
suppresses near-threshold detections in the real listener loop, that the hard
lockout drops everything for its window, that the slow ramp restores firing,
and — the SAFETY contract — that with no ``on_sleep`` ever called the detection
path is byte-for-byte unchanged.

We drive the *real* ``_loop()`` with a fake mic/frontend (same harness shape as
``tests/test_wakewords.py``) and a fake detector that faithfully mimics
``pymicro_wakeword.MicroWakeWord``: it carries a settable ``probability_cutoff``
and fires iff its current ``prob`` strictly exceeds that cutoff. That is the
exact seam the listener uses — it sets ``detector.probability_cutoff =
schedule.effective_threshold(base, now)`` on every tick — so these tests
exercise production logic, not a re-implementation of it.

A controllable monotonic clock is injected by monkeypatching
``listener.time.monotonic`` so each phase boundary (lockout / plateau / ramp)
is pinned exactly, the same way the pure schedule tests inject ``now``.
"""

from __future__ import annotations

import sys
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.wakewords import listener as listener_mod
from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener
from reachy_subconscious_expression_app.wakewords.sensitivity import (
    DEFAULT_LOCKOUT_S,
    DEFAULT_LOWSENS_S,
    DEFAULT_MAX_THRESH_DELTA,
    DEFAULT_RAMP_S,
)

# Non-zero epoch so we prove the curve is relative to sleep_start, not t=0.
T0 = 1_000_000.0

# Phase boundaries measured from on_sleep(now=T0), with the default knobs.
LOCKOUT_END = T0 + DEFAULT_LOCKOUT_S                         # 10 s
PLATEAU_END = LOCKOUT_END + DEFAULT_LOWSENS_S                # 10 s + 1 h
RAMP_END = PLATEAU_END + DEFAULT_RAMP_S                      # ... + 24 h

# A representative base detector cutoff. okay_nabu et al. ship cutoffs in this
# region; the exact value doesn't matter, only that the near-threshold prob we
# pick sits just above it (fires at base) but below base + MAX_THRESH_DELTA.
BASE_CUTOFF = 0.5
# A probability that clears the BASE cutoff (would fire normally) but NOT the
# fully-raised cutoff (base + MAX_THRESH_DELTA) the curve imposes while least
# sensitive. 0.6 > 0.5 but 0.6 < 0.5 + 0.30 = 0.80.
NEAR_THRESHOLD_PROB = 0.60
assert NEAR_THRESHOLD_PROB > BASE_CUTOFF
assert NEAR_THRESHOLD_PROB < BASE_CUTOFF + DEFAULT_MAX_THRESH_DELTA


class _FakeMicroDetector:
    """Faithful stand-in for ``pymicro_wakeword.MicroWakeWord``.

    Mirrors the real contract the listener depends on:

    * a settable ``probability_cutoff`` (the listener overwrites this each tick
      with ``schedule.effective_threshold(base, now)``), and
    * ``process_streaming(features)`` returning ``prob > probability_cutoff`` —
      i.e. the detector's OWN gate, exactly like the real
      ``prob_mean > self.probability_cutoff``.

    ``prob`` is the per-frame probability the room is currently producing; tests
    set it to simulate a near-threshold utterance. ``reset()`` is counted so we
    can assert the M82 re-arm reset still runs.
    """

    def __init__(self, prob: float, probability_cutoff: float = BASE_CUTOFF):
        self.prob = prob
        self.probability_cutoff = probability_cutoff
        self.calls = 0
        self.reset_calls = 0

    def process_streaming(self, features):
        self.calls += 1
        return self.prob > self.probability_cutoff

    def reset(self):
        self.reset_calls += 1


def _run_loop_with_fake_audio(
    listener: WakeWordListener,
    detectors_by_name: dict[str, _FakeMicroDetector],
    monkeypatch,
    n_frames: int = 5,
    frame_hook=None,
) -> None:
    """Drive the REAL ``_loop()`` with a fake mic/frontend + pre-baked detectors.

    Same shape as the harness in ``tests/test_wakewords.py``: fake sounddevice
    InputStream that yields ``n_frames`` zero buffers then flips the stop event,
    a one-feature-per-call MicroWakeWordFeatures stub, the registry loader
    pointed at our fakes, and a no-op ambient-noise publisher. ``frame_hook`` (if
    given) runs at the start of each read so a test can advance the clock / arm
    state mid-loop.
    """
    frame_counter = {"n": 0}

    class _FakeStream:
        def __init__(self, *_a, **_kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_a):
            return False

        def read(self, block_size):
            frame_counter["n"] += 1
            if frame_hook is not None:
                frame_hook(frame_counter["n"])
            if frame_counter["n"] >= n_frames:
                listener._stop.set()
            return (np.zeros((block_size, 1), dtype=np.int16), False)

    fake_sd = types.ModuleType("sounddevice")
    fake_sd.InputStream = _FakeStream  # type: ignore[attr-defined]

    class _FakeFrontend:
        def process_samples(self, pcm):
            return [0.0] * 40

    fake_pmf = types.ModuleType("pymicro_features")
    fake_pmf.MicroFrontend = _FakeFrontend  # type: ignore[attr-defined]

    class _FakeFeaturesGen:
        def process_streaming(self, pcm):
            yield np.zeros((1, 1, 40), dtype=np.float32)

    fake_pmw = types.ModuleType("pymicro_wakeword")
    fake_pmw.MicroWakeWordFeatures = _FakeFeaturesGen  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "sounddevice", fake_sd)
    monkeypatch.setitem(sys.modules, "pymicro_features", fake_pmf)
    monkeypatch.setitem(sys.modules, "pymicro_wakeword", fake_pmw)

    def _fake_load(name, models_dir=None):
        if name not in detectors_by_name:
            raise ValueError(f"unknown wake model {name!r}")
        return detectors_by_name[name]

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.wakewords.listener."
        "wakeword_registry.load",
        _fake_load,
    )

    class _NoopPublisher:
        def start(self):
            pass

        def stop(self):
            pass

        def update_rms(self, rms):
            pass

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.wakewords.listener."
        "ambient_noise.get_publisher",
        lambda: _NoopPublisher(),
    )

    listener._loop()


@pytest.fixture
def frozen_clock(monkeypatch):
    """Inject a controllable monotonic clock into the listener module.

    Returns a 1-element list holding "now"; the loop's ``time.monotonic()`` (and
    therefore the cooldown + every schedule query the loop makes) reads it.
    Default well past T0 so a bare run isn't accidentally inside a lockout.
    """
    holder = [T0 + 10 * DEFAULT_RAMP_S]
    monkeypatch.setattr(listener_mod.time, "monotonic", lambda: holder[0])
    return holder


# ---- 1. hard lockout: detection within 10 s does NOT fire ---------------


def test_detection_within_lockout_does_not_fire(monkeypatch, frozen_clock):
    """After on_sleep, a would-be detection inside the 10 s lockout is dropped."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # A STRONG detection (prob clears even the fully-raised cutoff) — proving the
    # lockout is unconditional, not just a threshold raise.
    det = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)

    # Engage at T0, then run the loop 5 s into the lockout window.
    listener.on_sleep(now=T0)
    frozen_clock[0] = T0 + 5.0  # 5 s < LOCKOUT_S (10 s)

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert fired == [], f"lockout must suppress all wakes, got {fired}"
    assert listener.sensitivity_schedule.is_locked(T0 + 5.0) is True


# ---- 2. least-sensitive plateau: near-threshold does NOT fire -----------


def test_near_threshold_detection_suppressed_in_lowsens_window(
    monkeypatch, frozen_clock,
):
    """In the plateau a prob that WOULD fire at base does not clear the raised
    cutoff, so on_detected never fires."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(
        prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF,
    )

    listener.on_sleep(now=T0)
    # Squarely in the least-sensitive plateau (after lockout, before ramp).
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert fired == [], (
        "near-threshold prob must not clear the raised cutoff in the "
        f"low-sensitivity window, got {fired}"
    )
    # Confirm the seam actually moved the detector's cutoff up past the prob.
    assert det.probability_cutoff > NEAR_THRESHOLD_PROB
    assert det.calls >= 1  # frames really were routed (not just disarmed)


# ---- 3. after the ramp: fires normally ----------------------------------


def test_detection_fires_after_ramp_completes(monkeypatch, frozen_clock):
    """Well past the ramp, sensitivity is back to 1.0 → the same near-threshold
    prob fires exactly as it would on the default path."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(
        prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF,
    )

    listener.on_sleep(now=T0)
    frozen_clock[0] = RAMP_END + 1.0  # past end-of-ramp → sensitivity 1.0

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert any(name == "okay_nabu" for name, _ in fired), (
        f"after the ramp the near-threshold prob must fire, got {fired}"
    )
    # Threshold restored to base (within float tolerance): byte-for-byte normal.
    assert det.probability_cutoff == pytest.approx(BASE_CUTOFF)


def test_detection_fires_partway_up_the_ramp(monkeypatch, frozen_clock):
    """Far enough up the ramp that the raised cutoff has relaxed below the prob,
    the detection fires again — proving the curve genuinely RAMPS, not just
    flips off at the end."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(
        prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF,
    )

    listener.on_sleep(now=T0)
    # At ramp fraction f, cutoff = base + (1-f)*MAX_DELTA. We need cutoff <
    # NEAR_THRESHOLD_PROB ⇒ (1-f)*0.30 < 0.10 ⇒ f > 0.667. Pick f = 0.9.
    frac = 0.9
    frozen_clock[0] = PLATEAU_END + frac * DEFAULT_RAMP_S

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert any(name == "okay_nabu" for name, _ in fired), (
        f"high up the ramp the relaxed cutoff should let the prob fire, got {fired}"
    )
    assert det.probability_cutoff < NEAR_THRESHOLD_PROB


# ---- 4. clear() / on_wake restores immediate firing ---------------------


def test_on_wake_clears_curve_and_restores_firing(monkeypatch, frozen_clock):
    """on_wake() mid-lockout disengages the curve → the next detection fires
    immediately even though we're still within what would have been the
    lockout window."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(
        prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF,
    )

    # Engage, then immediately clear (a genuine wake was accepted).
    listener.on_sleep(now=T0)
    listener.on_wake()
    assert listener.sensitivity_schedule.engaged is False

    # Still only 2 s past sleep — would be deep in the lockout had we not cleared.
    frozen_clock[0] = T0 + 2.0

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert any(name == "okay_nabu" for name, _ in fired), (
        f"on_wake must restore immediate firing, got {fired}"
    )
    # Cleared curve is the identity: cutoff left exactly at base.
    assert det.probability_cutoff == pytest.approx(BASE_CUTOFF)
    assert listener.sensitivity_schedule.is_locked(T0 + 2.0) is False


def test_second_sleep_restarts_lockout_from_scratch(monkeypatch, frozen_clock):
    """After a wake clears the curve, a second on_sleep re-arms a fresh lockout
    from the new sleep_start — a detection right after it is suppressed again."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)

    listener.on_sleep(now=T0)
    listener.on_wake()  # genuine wake → curve cleared
    # Second sleep much later; lockout is relative to THIS sleep_start.
    second_sleep = T0 + 5 * DEFAULT_RAMP_S
    listener.on_sleep(now=second_sleep)
    frozen_clock[0] = second_sleep + 3.0  # 3 s into the new lockout

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert fired == [], (
        f"a second sleep must re-arm the lockout from scratch, got {fired}"
    )
    assert listener.sensitivity_schedule.is_locked(second_sleep + 3.0) is True


# ---- 5. SAFETY: no on_sleep ever → firing is unchanged ------------------


def test_no_on_sleep_firing_is_unchanged(monkeypatch, frozen_clock):
    """The core safety contract: with the curve NEVER engaged, the detection
    path is identical to today — the detector's cutoff is untouched and a
    near-threshold prob fires exactly as it always has."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    det = _FakeMicroDetector(
        prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF,
    )

    # NO on_sleep — schedule stays in its identity state.
    assert listener.sensitivity_schedule.engaged is False
    # Even pin the clock to where a lockout WOULD be, to prove non-engagement —
    # not the clock — is what keeps the path open.
    frozen_clock[0] = T0 + 1.0

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert any(name == "okay_nabu" for name, _ in fired), (
        f"with no sleep the near-threshold prob must fire normally, got {fired}"
    )
    # Identity: effective_threshold(base) == base when not engaged, so the
    # listener writes the base value straight back — cutoff is unchanged.
    assert det.probability_cutoff == pytest.approx(BASE_CUTOFF)
    assert listener.sensitivity_schedule.is_locked(T0 + 1.0) is False


def test_strong_detection_unaffected_by_engaged_curve_after_lockout(
    monkeypatch, frozen_clock,
):
    """A genuinely strong utterance (prob clears even the fully-raised cutoff)
    still fires in the plateau — the curve raises the bar, it does not deafen.
    This guards against the curve being mis-tuned into permanent deafness."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # 0.95 > base + MAX_DELTA (0.80) → clears even the hardest cutoff.
    det = _FakeMicroDetector(prob=0.95, probability_cutoff=BASE_CUTOFF)

    listener.on_sleep(now=T0)
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0  # plateau

    _run_loop_with_fake_audio(
        listener, {"okay_nabu": det}, monkeypatch, n_frames=4,
    )

    assert any(name == "okay_nabu" for name, _ in fired), (
        "a strong utterance must still wake the robot in the plateau "
        f"(curve raises, not deafens), got {fired}"
    )


# ---- 5c. OWW score-gate: raw-score detectors always gated at base --------
#
# OpenWakeWord detectors have no probability_cutoff; process_streaming() yields
# raw float scores. Before the fix, a truthy float (e.g. 0.01) would wake the
# robot even without the sensitivity curve engaged. The fix: always gate OWW
# scores against effective_threshold(_DEFAULT_SCORE_BASE, now) — which equals
# _DEFAULT_SCORE_BASE (0.5) when not engaged, and the raised value when engaged.


class _FakeOWWDetector:
    """Stand-in for an OpenWakeWord detector.

    Critically, it has NO ``probability_cutoff`` attribute (so base_cutoff is
    None in the listener) and process_streaming() returns a list of floats.
    """

    def __init__(self, scores: list):
        self.scores = scores
        self.calls = 0

    def process_streaming(self, features):
        self.calls += 1
        return list(self.scores)

    def reset(self):
        pass


def test_oww_low_score_does_not_fire_without_sleep(monkeypatch, frozen_clock):
    """An OWW score below the base threshold (0.5) must NOT fire the robot even
    without the sensitivity curve engaged.  Before the fix, any truthy float
    (e.g. 0.01) would pass through because the engaged-gate guarded the only
    numeric check."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # 0.3 > 0 (truthy) but 0.3 < 0.5 (_DEFAULT_SCORE_BASE) — should NOT fire.
    det = _FakeOWWDetector(scores=[0.3])
    assert not hasattr(det, "probability_cutoff")

    assert listener.sensitivity_schedule.engaged is False

    _run_loop_with_fake_audio(listener, {"okay_nabu": det}, monkeypatch, n_frames=4)

    assert fired == [], (
        "OWW score 0.3 is below the 0.5 base threshold and must not wake the robot; "
        f"got {fired}"
    )


def test_oww_high_score_fires_without_sleep(monkeypatch, frozen_clock):
    """An OWW score above the base threshold (0.5) DOES fire the robot when the
    sensitivity curve is not engaged — proves the gate is permissive for genuine
    detections, not just restrictive for low noise."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # 0.8 > 0.5 (_DEFAULT_SCORE_BASE) → should fire.
    det = _FakeOWWDetector(scores=[0.8])

    assert listener.sensitivity_schedule.engaged is False

    _run_loop_with_fake_audio(listener, {"okay_nabu": det}, monkeypatch, n_frames=4)

    assert any(name == "okay_nabu" for name, _ in fired), (
        f"OWW score 0.8 exceeds the 0.5 base threshold and must wake the robot; "
        f"got {fired}"
    )


def test_oww_score_suppressed_during_sleep_plateau(monkeypatch, frozen_clock):
    """An OWW score that clears the base threshold (0.5) is STILL suppressed
    if the sleep curve is engaged and the score doesn't clear the raised threshold.
    (Raised threshold = base + MAX_THRESH_DELTA = 0.5 + 0.12 = 0.62 by default.)"""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "okay_nabu", on_detected=lambda name, score: fired.append((name, score)),
    )
    # 0.55 > 0.5 (base) but 0.55 < 0.5 + 0.12 (raised) → suppressed in plateau.
    det = _FakeOWWDetector(scores=[0.55])

    listener.on_sleep(now=T0)
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0  # mid-plateau

    _run_loop_with_fake_audio(listener, {"okay_nabu": det}, monkeypatch, n_frames=4)

    assert fired == [], (
        "OWW score 0.55 clears the base 0.5 threshold but not the raised sleep "
        f"threshold; must not fire in the plateau; got {fired}"
    )


# ---- 5b. listener.is_wake_locked() public read (M91) --------------------
#
# The WebUI simulate_wake verb bypasses the audio loop, so it can't see the
# in-loop hard-lockout gate. is_wake_locked() exposes exactly that state so the
# guardian can drop a sim wake during the same window a real audio wake can't
# cross. These pin the method to the schedule's own is_locked at rest, during
# the lockout, and once the lockout has passed.


def test_is_wake_locked_false_at_rest():
    """No on_sleep ever → the schedule is at its identity state, so a wake is
    NOT hard-locked (a sim wake would proceed exactly as today)."""
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    assert listener.sensitivity_schedule.engaged is False
    assert listener.is_wake_locked() is False


def test_is_wake_locked_true_during_lockout_false_after():
    """During the hard-lockout window is_wake_locked is True; once the lockout
    edge passes it is False — mirroring WakeSensitivitySchedule.is_locked. We
    pass an explicit ``now`` so no real clock is involved."""
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener.on_sleep(now=T0)
    # Inside the lockout (mid-window and just before the exclusive edge).
    assert listener.is_wake_locked(now=T0 + DEFAULT_LOCKOUT_S / 2.0) is True
    assert listener.is_wake_locked(now=LOCKOUT_END - 0.001) is True
    # The lockout edge is exclusive: at/after it, no longer hard-locked
    # (the plateau is least-sensitive but does NOT report locked).
    assert listener.is_wake_locked(now=LOCKOUT_END) is False
    assert listener.is_wake_locked(now=PLATEAU_END - 1.0) is False


def test_is_wake_locked_matches_schedule_and_clears_on_wake():
    """is_wake_locked tracks the schedule's is_locked, and on_wake (a genuine
    wake) clears it immediately even mid-lockout."""
    listener = WakeWordListener("okay_nabu", on_detected=lambda *a: None)
    listener.on_sleep(now=T0)
    probe = T0 + 3.0
    assert listener.is_wake_locked(now=probe) is (
        listener.sensitivity_schedule.is_locked(probe) is True
    )
    assert listener.is_wake_locked(now=probe) is True
    listener.on_wake()
    assert listener.is_wake_locked(now=probe) is False


# ---- 6. Guardian wiring: sleep() engages, wake()/_on_wake_event clear ----
#
# These prove the orchestrator calls the listener's on_sleep/on_wake at the
# right lifecycle points, using a fake listener (no robot, no audio thread).

from reachy_subconscious_expression_app.guardian.orchestrator import (  # noqa: E402
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue  # noqa: E402
from reachy_subconscious_expression_app.subconscious.state_machine import (  # noqa: E402
    State,
    StateMachine,
)


class _RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []

    def start(self) -> None:
        self.events.append("start")

    def stop(self) -> None:
        self.events.append("stop")


class _FakeListener:
    """Minimal stand-in for WakeWordListener: records on_sleep / on_wake and
    the re-arm calls (resume/pause) the guardian makes around them.

    The guardian only touches a handful of listener methods on the sleep/wake
    paths; we record the ones M89 cares about plus the arm methods so the test
    can assert ordering (on_sleep must follow the resume/re-arm)."""

    def __init__(self, *, wake_locked: bool = False) -> None:
        self.calls: list[str] = []
        self.on_sleep_args: list[float | None] = []
        self._armed = True
        # M91: simulate the hard-lockout the simulate_wake gate consults.
        self._wake_locked = wake_locked

    # M89 hooks
    def on_sleep(self, now=None) -> None:
        self.calls.append("on_sleep")
        self.on_sleep_args.append(now)

    def on_wake(self) -> None:
        self.calls.append("on_wake")

    # M91 hard-lockout read used by the simulate_wake faithfulness gate.
    def is_wake_locked(self, now=None) -> bool:
        self.calls.append("is_wake_locked")
        return self._wake_locked

    # arm/disarm surface used by sleep()/wake()
    def resume(self) -> None:
        self.calls.append("resume")
        self._armed = True

    def pause(self) -> None:
        self.calls.append("pause")
        self._armed = False

    def is_armed(self) -> bool:
        return self._armed

    # stop() is called on guardian teardown in some paths; harmless no-op.
    def stop(self, timeout: float = 2.0) -> None:
        self.calls.append("stop")


@pytest.fixture
def fake_guardian(tmp_path, monkeypatch):
    """A Guardian with subconscious spawn/stop stubbed and a fake listener
    injected, so sleep()/wake() run their real bodies without a robot."""
    from reachy_subconscious_expression_app.behaviours import listening
    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "suspend_for_conversation", lambda: None)
    monkeypatch.setattr(listening, "restore_after_conversation", lambda: None)
    g = Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    listener = _FakeListener()
    g._listener = listener
    return g, listener


def test_guardian_sleep_engages_curve_after_rearm(fake_guardian):
    """sleep() must call on_sleep AFTER the M82 re-arm (resume), so the curve
    starts the moment we go to sleep, on the freshly-reset detectors."""
    g, listener = fake_guardian
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert "on_sleep" in listener.calls, listener.calls
    # on_sleep follows the re-arm (resume) — order matters: reset-then-engage.
    assert listener.calls.index("resume") < listener.calls.index("on_sleep")
    # A monotonic-ish clock value was passed (not None) so it matches the
    # listener's detection clock.
    assert listener.on_sleep_args and listener.on_sleep_args[-1] is not None


def test_guardian_wake_clears_curve(fake_guardian):
    """wake() from SLEEPING must clear the curve so the resulting session is
    never suppressed."""
    g, listener = fake_guardian
    g.state = StateMachine(initial=State.SLEEPING)
    assert g.wake("test") is True
    assert g.state.current == State.LISTENING
    assert "on_wake" in listener.calls, listener.calls


def test_guardian_on_wake_event_clears_curve(fake_guardian):
    """A wake event accepted from SLEEPING clears the curve (covers the wake()
    path); the clear happens up front in _on_wake_event too."""
    g, listener = fake_guardian
    g.state = StateMachine(initial=State.SLEEPING)
    g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current == State.LISTENING
    assert "on_wake" in listener.calls, listener.calls


def test_guardian_idle_resummon_clears_curve(fake_guardian, tmp_path, monkeypatch):
    """A wake event while already IDLE (re-summon, no wake() call) still clears
    the curve via the up-front _on_wake_event clear — the IDLE edge."""
    g, listener = fake_guardian
    # IDLE re-summon path touches the activity file + conscious.start only.
    monkeypatch.setattr(g, "touch_activity", lambda: None)
    g.state = StateMachine(initial=State.IDLE)
    g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current == State.IDLE  # no transition on re-summon
    assert "on_wake" in listener.calls, listener.calls


def test_guardian_sleep_wake_without_listener_is_safe(tmp_path):
    """SAFETY/robustness: with no listener (tests / pre-run()), the M89 hooks
    are best-effort no-ops and never break the lifecycle transitions."""
    g = Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    assert g._listener is None
    assert g.sleep("test") is True
    assert g.state.current == State.SLEEPING
    assert g.wake("test") is True
    assert g.state.current == State.LISTENING


# ---- 7. simulate_wake faithfulness during the hard lockout (M91) ---------
#
# The WebUI simulate_wake verb routes _handle_request_verb -> _on_wake_event
# directly, bypassing the audio listener where the M89 hard-lockout lives. So
# without a gate a sim wake could wake the robot during the ~10 s shut-out a
# real audio wake can never cross. These prove the gate: with the listener
# reporting hard-locked the verb does NOT call _on_wake_event; with not-locked
# it proceeds exactly as before.

import reachy_subconscious_expression_app.core.live_contracts as live_contracts  # noqa: E402


def test_simulate_wake_suppressed_during_hard_lockout(tmp_path, monkeypatch, caplog):
    """Listener reports hard-locked → the simulate_wake verb drops the sim and
    does NOT call _on_wake_event (the robot stays asleep through the lockout)."""
    g = Guardian(
        state=StateMachine(initial=State.SLEEPING),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    g._listener = _FakeListener(wake_locked=True)

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        g, "_on_wake_event", lambda name, score, **kwargs: called.append((name, score)),
    )

    with caplog.at_level("INFO"):
        g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, "ui")

    assert called == [], "sim wake must be suppressed during the hard lockout"
    assert g.state.current == State.SLEEPING  # stayed asleep
    assert "is_wake_locked" in g._listener.calls
    assert any("simulate_wake suppressed" in r.message for r in caplog.records)


def test_simulate_wake_proceeds_when_not_locked(tmp_path, monkeypatch):
    """Listener reports NOT locked → the verb proceeds exactly as today,
    invoking _on_wake_event with the model and score=1.0."""
    g = Guardian(
        state=StateMachine(initial=State.SLEEPING),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    g._listener = _FakeListener(wake_locked=False)

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        g, "_on_wake_event", lambda name, score, **kwargs: called.append((name, score)),
    )

    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, "ui",
                           arg="okay_nabu")

    assert called == [("okay_nabu", 1.0)], (
        "an unlocked sim wake must run the full wake path with score=1.0"
    )
    assert "is_wake_locked" in g._listener.calls


def test_simulate_wake_proceeds_when_no_listener(tmp_path, monkeypatch):
    """Best-effort: with no listener (tests / pre-run()) the gate reads as
    not-locked, so the sim button is never wedged — the verb proceeds."""
    g = Guardian(
        state=StateMachine(initial=State.SLEEPING),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    assert g._listener is None

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        g, "_on_wake_event", lambda name, score, **kwargs: called.append((name, score)),
    )

    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, "ui",
                           arg="okay_nabu")

    assert called == [("okay_nabu", 1.0)]


def test_simulate_wake_proceeds_when_lock_probe_raises(tmp_path, monkeypatch):
    """Best-effort: if the listener's is_wake_locked raises, the gate treats it
    as not-locked and proceeds — an error must never wedge the sim button."""
    g = Guardian(
        state=StateMachine(initial=State.SLEEPING),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None

    class _BoomListener(_FakeListener):
        def is_wake_locked(self, now=None) -> bool:
            raise RuntimeError("probe blew up")

    g._listener = _BoomListener()

    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        g, "_on_wake_event", lambda name, score, **kwargs: called.append((name, score)),
    )

    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, "ui",
                           arg="okay_nabu")

    assert called == [("okay_nabu", 1.0)]


# ---- 8. armed realtime test: hey_mycroft at normal sensitivity ----------
#
# The button/arm path still sleeps and waits for hey_mycroft. The post-sleep
# low-sensitivity window (and the 10 s lockout) made that model undetectable.
# While the one-shot arm is live, hey_mycroft uses the base cutoff; other
# models keep the curve. After disarm / expiry the curve is restored.


@pytest.fixture
def armed_realtime_env(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.conversation import realtime_guard as rg
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    pf = tmp_path / "pipes.json"
    pf.write_text('{"hey_mycroft": {"conversation": "openai", '
                  '"realtime_model": "gpt-realtime-mini"}}')
    monkeypatch.setenv("REACHY_WAKE_PIPELINE_FILE", str(pf))
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-test-realtime")
    rg._reset_for_tests()
    yield rg
    rg._reset_for_tests()


def test_hey_mycroft_fires_at_base_cutoff_in_plateau_while_armed(
        monkeypatch, frozen_clock, armed_realtime_env):
    """Near-threshold hey_mycroft (fires at base, not at raised cutoff) must
    wake during the post-sleep plateau while the realtime test is armed."""
    rg = armed_realtime_env
    rg.arm(source="webui")
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["okay_nabu", "hey_mycroft"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    nabu = _FakeMicroDetector(prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF)
    myc = _FakeMicroDetector(prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF)
    listener.on_sleep(now=T0)
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0
    _run_loop_with_fake_audio(
        listener, {"okay_nabu": nabu, "hey_mycroft": myc}, monkeypatch, n_frames=4,
    )
    assert any(name == "hey_mycroft" for name, _ in fired), (
        f"armed hey_mycroft must fire at normal sensitivity in the plateau, got {fired}"
    )
    assert all(name != "okay_nabu" for name, _ in fired), (
        f"okay_nabu must keep the raised cutoff while armed, got {fired}"
    )
    assert myc.probability_cutoff == pytest.approx(BASE_CUTOFF)
    assert nabu.probability_cutoff > NEAR_THRESHOLD_PROB


def test_hey_mycroft_still_suppressed_in_plateau_when_not_armed(
        monkeypatch, frozen_clock, armed_realtime_env):
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "hey_mycroft",
        on_detected=lambda name, score: fired.append((name, score)),
    )
    myc = _FakeMicroDetector(prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF)
    listener.on_sleep(now=T0)
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0
    _run_loop_with_fake_audio(
        listener, {"hey_mycroft": myc}, monkeypatch, n_frames=4,
    )
    assert fired == [], (
        f"unarmed hey_mycroft must keep the post-sleep raised cutoff, got {fired}"
    )


def test_hey_mycroft_lockout_lifted_only_while_armed(
        monkeypatch, frozen_clock, armed_realtime_env):
    """The 10 s hard lockout is also lifted for hey_mycroft during the arm
    window so the button path is startable immediately after sleep."""
    rg = armed_realtime_env
    rg.arm(source="webui")
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["okay_nabu", "hey_mycroft"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    nabu = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    myc = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    listener.on_sleep(now=T0)
    frozen_clock[0] = T0 + 5.0  # inside lockout
    _run_loop_with_fake_audio(
        listener, {"okay_nabu": nabu, "hey_mycroft": myc}, monkeypatch, n_frames=4,
    )
    assert any(name == "hey_mycroft" for name, _ in fired), (
        f"armed hey_mycroft must be detectable during lockout, got {fired}"
    )
    assert all(name != "okay_nabu" for name, _ in fired), (
        f"okay_nabu must stay lockout-suppressed, got {fired}"
    )


def test_hey_mycroft_curve_restored_after_disarm(
        monkeypatch, frozen_clock, armed_realtime_env):
    rg = armed_realtime_env
    rg.arm(source="webui")
    rg.disarm()
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        "hey_mycroft",
        on_detected=lambda name, score: fired.append((name, score)),
    )
    myc = _FakeMicroDetector(prob=NEAR_THRESHOLD_PROB, probability_cutoff=BASE_CUTOFF)
    listener.on_sleep(now=T0)
    frozen_clock[0] = LOCKOUT_END + DEFAULT_LOWSENS_S / 2.0
    _run_loop_with_fake_audio(
        listener, {"hey_mycroft": myc}, monkeypatch, n_frames=4,
    )
    assert fired == [], (
        f"after disarm hey_mycroft must use the raised cutoff again, got {fired}"
    )


def test_simulate_wake_hey_mycroft_proceeds_during_lockout_when_armed(
        tmp_path, monkeypatch, armed_realtime_env):
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    rg = armed_realtime_env
    rg.arm(source="webui")
    g = Guardian(
        state=StateMachine(initial=State.SLEEPING),
        queue=DesiresQueue(path=tmp_path / "d.jsonl"),
        conscious=_RecordingHook(),
    )
    g._stop_subconscious = lambda: None
    g._spawn_subconscious = lambda: None
    g._listener = _FakeListener(wake_locked=True)
    called: list[tuple[str, float]] = []
    monkeypatch.setattr(
        g, "_on_wake_event", lambda name, score, **kwargs: called.append((name, score)),
    )
    g._handle_request_verb(live_contracts.VERB_SIMULATE_WAKE, "ui",
                           arg="hey_mycroft")
    assert called == [("hey_mycroft", 1.0)]
