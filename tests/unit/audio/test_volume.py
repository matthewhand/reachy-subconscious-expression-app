"""Unit tests for the ALSA volume controller (reachy_..._app/volume.py).

Everything is injected — a fake ``runner`` records the amixer argv (so we
never shell out) and a fake sleep/clock keeps fades instant + deterministic.
No motors, no robot connection, no real audio.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import List, Optional, Sequence

import pytest

from reachy_subconscious_expression_app.audio import volume
from reachy_subconscious_expression_app.audio.volume import VolumeController


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeRunner:
    """Records every amixer argv and returns a canned CompletedProcess-ish.

    ``sget_stdout`` is what `sget` calls report on stdout (for percent
    parsing). ``returncode`` lets a test simulate a non-zero amixer exit.
    ``raises`` makes the runner blow up like amixer-not-found.
    """

    def __init__(
        self,
        sget_stdout: str = "",
        returncode: int = 0,
        raises: Optional[Exception] = None,
    ) -> None:
        self.calls: List[List[str]] = []
        self._sget_stdout = sget_stdout
        self._returncode = returncode
        self._raises = raises

    def __call__(self, argv: Sequence[str]) -> object:
        self.calls.append(list(argv))
        if self._raises is not None:
            raise self._raises
        stdout = self._sget_stdout if "sget" in argv else ""
        return SimpleNamespace(returncode=self._returncode, stdout=stdout, stderr="")


class FakeClock:
    """Deterministic sleep + monotonic clock. Records every sleep duration."""

    def __init__(self) -> None:
        self.t = 0.0
        self.sleeps: List[float] = []

    def sleep(self, dt: float) -> None:
        self.sleeps.append(dt)
        self.t += dt

    def now(self) -> float:
        return self.t


# A realistic `amixer sget PCM` capture from this host (level edited to 62%).
SAMPLE_SGET = """Simple mixer control 'PCM',0
  Capabilities: pvolume pswitch
  Playback channels: Front Left - Front Right
  Limits: Playback 0 - 60
  Mono:
  Front Left: Playback 37 [62%] [-12.00dB] [on]
  Front Right: Playback 37 [62%] [-12.00dB] [on]
"""


# --------------------------------------------------------------------------
# Construction / control-name resolution
# --------------------------------------------------------------------------


def test_default_control_is_pcm():
    vc = VolumeController(runner=FakeRunner())
    assert vc.control == "PCM"
    assert volume.DEFAULT_CONTROL == "PCM"


def test_control_from_env(monkeypatch):
    monkeypatch.setenv(volume.ENV_CONTROL, "Master")
    vc = VolumeController(runner=FakeRunner())
    assert vc.control == "Master"


def test_explicit_control_overrides_env(monkeypatch):
    monkeypatch.setenv(volume.ENV_CONTROL, "Master")
    vc = VolumeController(runner=FakeRunner(), control="Speaker")
    assert vc.control == "Speaker"


# --------------------------------------------------------------------------
# set_percent — clamping, args, unmute
# --------------------------------------------------------------------------


def test_set_percent_emits_sset_with_unmute():
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    assert vc.set_percent(50) is True
    assert runner.calls == [
        ["amixer", "sset", "PCM", "50%", "unmute"],
        ["amixer", "sset", "PCM,1", "50%", "unmute"],
    ]


def test_set_percent_clamps_high():
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    vc.set_percent(150)
    assert ["amixer", "sset", "PCM", "100%", "unmute"] in runner.calls
    assert ["amixer", "sset", "PCM,1", "100%", "unmute"] in runner.calls


def test_set_percent_clamps_low():
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    vc.set_percent(-20)
    assert ["amixer", "sset", "PCM", "0%", "unmute"] in runner.calls
    assert ["amixer", "sset", "PCM,1", "0%", "unmute"] in runner.calls


def test_set_percent_uses_configured_control():
    runner = FakeRunner()
    vc = VolumeController(runner=runner, control="Speaker")
    vc.set_percent(30)
    assert runner.calls == [
        ["amixer", "sset", "Speaker", "30%", "unmute"],
        ["amixer", "sset", "Speaker,1", "30%", "unmute"],
    ]


def test_set_percent_explicit_index_is_single():
    runner = FakeRunner()
    vc = VolumeController(runner=runner, control="PCM,0")
    vc.set_percent(40)
    assert runner.calls == [["amixer", "sset", "PCM,0", "40%", "unmute"]]


def test_set_percent_dual_opt_out(monkeypatch):
    monkeypatch.setenv("REACHY_VOLUME_DUAL", "0")
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    vc.set_percent(50)
    assert runner.calls == [["amixer", "sset", "PCM", "50%", "unmute"]]


# --------------------------------------------------------------------------
# current_percent — parsing
# --------------------------------------------------------------------------


def test_current_percent_parses_sample_output():
    runner = FakeRunner(sget_stdout=SAMPLE_SGET)
    vc = VolumeController(runner=runner)
    assert vc.current_percent() == 62
    assert runner.calls[0] == ["amixer", "sget", "PCM"]
    assert ["amixer", "sget", "PCM,1"] in runner.calls


def test_current_percent_returns_min_across_dual():
    """PCM,0 at 0% with PCM,1 at 100% must read as quiet (heard-path bug)."""
    class SplitRunner:
        def __init__(self):
            self.calls = []
        def __call__(self, argv):
            self.calls.append(list(argv))
            ctl = argv[2] if len(argv) > 2 else ""
            pct = "0%" if ctl == "PCM" else "100%"
            from types import SimpleNamespace
            return SimpleNamespace(returncode=0, stdout=f"Front Left: Playback [{pct}]", stderr="")
    runner = SplitRunner()
    vc = VolumeController(runner=runner)
    assert vc.current_percent() == 0


def test_current_percent_none_when_no_percent_token():
    runner = FakeRunner(sget_stdout="no percent here\n")
    vc = VolumeController(runner=runner)
    assert vc.current_percent() is None


# --------------------------------------------------------------------------
# fade — step walk, sleep count, early cancel
# --------------------------------------------------------------------------


def _sset_levels(runner: FakeRunner, control: str = "PCM") -> List[int]:
    """Extract the integer percents from recorded `sset` calls for one control."""
    out: List[int] = []
    for c in runner.calls:
        if len(c) >= 4 and c[1] == "sset" and c[2] == control:
            out.append(int(c[3].rstrip("%")))
    return out


def test_fade_walks_expected_steps_down():
    # start 100 -> target 0 in 5 steps: 80,60,40,20,0
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=5, total_s=10.0, sleep_fn=clock.sleep, now_fn=clock.now)

    assert _sset_levels(runner) == [80, 60, 40, 20, 0]
    # one sleep per step, each total_s/steps
    assert clock.sleeps == [2.0, 2.0, 2.0, 2.0, 2.0]


def test_fade_walks_expected_steps_up():
    # start 0 -> target 100 in 4 steps: 25,50,75,100
    runner = FakeRunner(sget_stdout="[0%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(100, steps=4, total_s=8.0, sleep_fn=clock.sleep, now_fn=clock.now)

    assert _sset_levels(runner) == [25, 50, 75, 100]
    assert clock.sleeps == [2.0, 2.0, 2.0, 2.0]


def test_fade_lands_exactly_on_target():
    # non-divisible delta still ends precisely on target
    runner = FakeRunner(sget_stdout="[50%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=3, total_s=3.0, sleep_fn=clock.sleep, now_fn=clock.now)
    levels = _sset_levels(runner)
    assert len(levels) == 3
    assert levels[-1] == 0


def test_fade_stops_early_when_cancel_flips():
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)

    # Cancel after the first two steps have been applied.
    counter = {"n": 0}

    def cancel() -> bool:
        # checked BEFORE each step: allow steps 0 and 1, cancel at step 2
        should = counter["n"] >= 2
        counter["n"] += 1
        return should

    vc.fade(0, steps=5, total_s=10.0, sleep_fn=clock.sleep,
            now_fn=clock.now, cancel_fn=cancel)

    levels = _sset_levels(runner)
    # only the first two waypoints applied; volume left there (not driven to 0)
    assert levels == [80, 60]
    # one sleep per applied step
    assert clock.sleeps == [2.0, 2.0]


def test_fade_cancel_before_first_step_applies_nothing():
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=5, total_s=10.0, sleep_fn=clock.sleep,
            now_fn=clock.now, cancel_fn=lambda: True)
    # sget happened, but no sset and no sleeps
    assert _sset_levels(runner) == []
    assert clock.sleeps == []


def test_fade_jumps_to_target_when_current_unreadable():
    # sget yields no percent -> can't interpolate -> jump straight to target
    runner = FakeRunner(sget_stdout="garbage\n")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=5, total_s=10.0, sleep_fn=clock.sleep, now_fn=clock.now)
    assert _sset_levels(runner) == [0]
    assert clock.sleeps == []


def test_fade_zero_steps_jumps_to_target():
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=0, total_s=10.0, sleep_fn=clock.sleep, now_fn=clock.now)
    assert _sset_levels(runner) == [0]
    assert clock.sleeps == []


# --------------------------------------------------------------------------
# fade_to_silence — env overrides
# --------------------------------------------------------------------------


def test_fade_to_silence_defaults(monkeypatch):
    monkeypatch.delenv(volume.ENV_FADE_STEPS, raising=False)
    monkeypatch.delenv(volume.ENV_FADE_S, raising=False)
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade_to_silence(sleep_fn=clock.sleep, now_fn=clock.now)

    # default 5 steps from 100 -> 0
    assert _sset_levels(runner) == [80, 60, 40, 20, 0]
    # default 10.0s / 5 steps = 2.0s each
    assert clock.sleeps == [2.0, 2.0, 2.0, 2.0, 2.0]


def test_fade_to_silence_honours_env_overrides(monkeypatch):
    monkeypatch.setenv(volume.ENV_FADE_STEPS, "2")
    monkeypatch.setenv(volume.ENV_FADE_S, "4.0")
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade_to_silence(sleep_fn=clock.sleep, now_fn=clock.now)

    # 2 steps from 100 -> 0: 50, 0
    assert _sset_levels(runner) == [50, 0]
    # 4.0s / 2 steps = 2.0s each
    assert clock.sleeps == [2.0, 2.0]


def test_fade_to_silence_cancellable(monkeypatch):
    monkeypatch.setenv(volume.ENV_FADE_STEPS, "5")
    monkeypatch.setenv(volume.ENV_FADE_S, "10.0")
    runner = FakeRunner(sget_stdout="[100%]")
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade_to_silence(cancel_fn=lambda: True, sleep_fn=clock.sleep, now_fn=clock.now)
    # cancelled immediately: nothing applied
    assert _sset_levels(runner) == []


# --------------------------------------------------------------------------
# restore_full
# --------------------------------------------------------------------------


def test_restore_full_sets_100_and_unmutes():
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    assert vc.restore_full() is True
    assert ["amixer", "sset", "PCM", "100%", "unmute"] in runner.calls
    assert ["amixer", "sset", "PCM,1", "100%", "unmute"] in runner.calls


# --------------------------------------------------------------------------
# Failure tolerance — never raise
# --------------------------------------------------------------------------


def test_set_percent_swallows_runner_exception():
    runner = FakeRunner(raises=FileNotFoundError("amixer"))
    vc = VolumeController(runner=runner)
    # must not raise
    assert vc.set_percent(50) is False


def test_set_percent_swallows_nonzero_returncode():
    runner = FakeRunner(returncode=1)
    vc = VolumeController(runner=runner)
    assert vc.set_percent(50) is False


def test_current_percent_swallows_runner_exception():
    runner = FakeRunner(raises=RuntimeError("boom"))
    vc = VolumeController(runner=runner)
    assert vc.current_percent() is None


def test_current_percent_none_on_nonzero_returncode():
    runner = FakeRunner(sget_stdout=SAMPLE_SGET, returncode=1)
    vc = VolumeController(runner=runner)
    assert vc.current_percent() is None


def test_fade_swallows_set_failures_and_jumps_to_target():
    # amixer fails on every call (nonzero rc): set_percent returns False AND
    # current_percent reads back None, so fade cannot interpolate. It must still
    # attempt the target set exactly once, do no interpolation sleeps, and never
    # raise (distinct from the unreadable-read case above: here the SET fails too).
    runner = FakeRunner(sget_stdout="[100%]", returncode=1)
    clock = FakeClock()
    vc = VolumeController(runner=runner)
    vc.fade(0, steps=5, total_s=10.0, sleep_fn=clock.sleep, now_fn=clock.now)
    assert _sset_levels(runner) == [0]   # still drove to the target despite the failure
    assert clock.sleeps == []            # no interpolation when the level is unreadable


def test_restore_full_swallows_exception():
    runner = FakeRunner(raises=OSError("nope"))
    vc = VolumeController(runner=runner)
    assert vc.restore_full() is False


def test_real_default_runner_does_not_raise_on_missing_amixer(monkeypatch):
    # Force the real subprocess runner to hit FileNotFoundError and confirm
    # the controller swallows it (amixer absent on a dev box).
    import reachy_subconscious_expression_app.audio.volume as volmod

    def boom(*a, **k):
        raise FileNotFoundError("amixer")

    monkeypatch.setattr(volmod.subprocess, "run", boom)
    vc = VolumeController()  # default subprocess runner
    assert vc.set_percent(50) is False
    assert vc.current_percent() is None


# --------------------------------------------------------------------------
# Chat silence-tool latch (Refs #53)
# --------------------------------------------------------------------------


def test_chat_user_muted_latch_roundtrip():
    volume.set_chat_user_muted(False)
    assert volume.chat_user_muted() is False
    volume.set_chat_user_muted(True)
    assert volume.chat_user_muted() is True
    volume.set_chat_user_muted(False)
    assert volume.chat_user_muted() is False


def test_restore_full_clears_chat_user_muted():
    volume.set_chat_user_muted(True)
    runner = FakeRunner()
    vc = VolumeController(runner=runner)
    vc.restore_full()
    assert volume.chat_user_muted() is False
    assert ["amixer", "sset", "PCM", "100%", "unmute"] in runner.calls
    assert ["amixer", "sset", "PCM,1", "100%", "unmute"] in runner.calls
