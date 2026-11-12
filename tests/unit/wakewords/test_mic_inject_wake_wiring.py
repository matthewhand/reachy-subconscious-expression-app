"""Injected clips reach the real wake-word loop (taps + detectors)."""

import numpy as np
import pytest

from reachy_subconscious_expression_app.audio import mic_inject as mi
from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener
from tests.unit.wakewords.test_listener_arm_hot_loop_88 import (
    _FakeMicroDetector,
    _run_loop_with_fake_audio,
)


class _Spy:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def mix(self, consumer, block):
        self.calls.append((consumer, len(block), block.dtype))
        out = np.array(block, copy=True)
        out[:] = self.value
        return out


@pytest.fixture
def spy(monkeypatch):
    s = _Spy(1234)
    monkeypatch.setattr(mi, "_singleton", s)
    yield s
    mi.reset_for_tests()


def test_wake_loop_feeds_injected_audio_to_taps_and_detectors(spy, monkeypatch):
    lst = WakeWordListener(["okay_nabu"], on_detected=lambda *a: None)
    seen = []
    rms = []
    lst.frame_tap = lambda pcm: seen.append(np.frombuffer(pcm, dtype=np.int16))
    lst.noise_tap = rms.append
    _run_loop_with_fake_audio(
        lst, {"okay_nabu": _FakeMicroDetector(0.0)}, monkeypatch, n_frames=3
    )
    assert spy.calls and all(c[0] == "wake" and c[2] == np.int16 for c in spy.calls)
    assert seen and all((s == 1234).all() for s in seen)
    assert rms and all(abs(r - 1234 / 32768) < 1e-3 for r in rms)
