"""Issue #88 — wake-word ``_loop`` computes the realtime-arm exemption
once per audio block, not once per model.

On-robot py-spy showed ``_realtime_arm_exempt`` → ``wants_realtime_chat``
→ ``arm_status`` at ~52% of a core in Statue/Sleep: 6 models × every
audio block, each re-opening the missing arm file. These tests drive the
real ``_loop`` with the fake-mic harness and never open an OpenAI session.
"""

from __future__ import annotations

import sys
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg
from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener

BASE_CUTOFF = 0.5


class _FakeMicroDetector:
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
    overflow_frames=(),
) -> None:
    """Drive the real ``_loop()`` with a fake mic + pre-baked detectors."""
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
            return (np.zeros((block_size, 1), dtype=np.int16),
                    frame_counter["n"] in overflow_frames)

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

SIX_MODELS = [
    "okay_nabu",
    "hey_mycroft",
    "okay_computer",
    "hey_home_assistant",
    "choo_choo_homie",
    "alexa",
]


@pytest.fixture
def isolated_rt(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.delenv("REACHY_OPENAI_REALTIME_KEY", raising=False)
    rg._reset_for_tests()
    yield tmp_path
    rg._reset_for_tests()


def test_n_blocks_times_six_models_call_arm_status_once_per_block(
        monkeypatch, isolated_rt):
    """The listener must not consult arm status once per model per block."""
    n_blocks = 24
    calls = {"n": 0}
    real = rg.arm_status

    def counting(*a, **k):
        calls["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(rg, "arm_status", counting)

    listener = WakeWordListener(
        list(SIX_MODELS),
        on_detected=lambda *_a: None,
    )
    dets = {
        name: _FakeMicroDetector(prob=0.0, probability_cutoff=BASE_CUTOFF)
        for name in SIX_MODELS
    }
    _run_loop_with_fake_audio(listener, dets, monkeypatch, n_frames=n_blocks)

    # One snapshot per audio block, not 6. Allow a couple of extras for
    # load/reload edges; never the 144 of the per-model path.
    assert calls["n"] <= n_blocks + 2, calls["n"]
    assert calls["n"] < n_blocks * 6


def test_n_blocks_times_six_models_open_arm_file_once_per_ttl(
        monkeypatch, isolated_rt):
    from pathlib import Path

    n_blocks = 24
    arm = isolated_rt / "arm.json"
    hits = {"n": 0}
    real = Path.read_text

    def counting(self, *a, **k):
        if self.name == arm.name:
            hits["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counting)

    listener = WakeWordListener(
        list(SIX_MODELS),
        on_detected=lambda *_a: None,
    )
    dets = {
        name: _FakeMicroDetector(prob=0.0, probability_cutoff=BASE_CUTOFF)
        for name in SIX_MODELS
    }
    _run_loop_with_fake_audio(listener, dets, monkeypatch, n_frames=n_blocks)

    # All blocks land in one TTL window (the loop is milliseconds).
    assert hits["n"] <= 2, hits["n"]
    assert hits["n"] < n_blocks


def test_unarmed_hey_mycroft_still_ignored(monkeypatch, isolated_rt):
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["hey_mycroft", "okay_nabu"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    myc = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    nabu = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)
    _run_loop_with_fake_audio(
        listener, {"hey_mycroft": myc, "okay_nabu": nabu},
        monkeypatch, n_frames=4,
    )
    assert all(name != "hey_mycroft" for name, _ in fired), fired
    assert any(name == "okay_nabu" for name, _ in fired), fired


def test_in_process_arm_is_honoured_on_the_next_block(
        monkeypatch, isolated_rt):
    """arm() from this process must not wait for the TTL to take effect."""
    fired: list[tuple[str, float]] = []
    listener = WakeWordListener(
        ["hey_mycroft"],
        on_detected=lambda name, score: fired.append((name, score)),
    )
    myc = _FakeMicroDetector(prob=0.99, probability_cutoff=BASE_CUTOFF)

    def hook(n: int) -> None:
        if n == 6:
            rg.arm(source="test")

    _run_loop_with_fake_audio(
        listener, {"hey_mycroft": myc}, monkeypatch,
        n_frames=12, frame_hook=hook,
    )
    assert any(name == "hey_mycroft" for name, _ in fired), fired


def test_stop_only_runs_without_the_normal_detector_pool(monkeypatch):
    wake, stop = _FakeMicroDetector(.95), _FakeMicroDetector(.95)
    wake_events, stop_events = [], []
    listener = WakeWordListener(
        "okay_nabu", lambda name, _: wake_events.append(name),
        on_stop=lambda name, _: stop_events.append(name),
    )
    listener.pause()
    listener.unload_models()
    listener.on_sleep()
    listener.set_stop_only(True)
    _run_loop_with_fake_audio(listener, {"okay_nabu": wake, "stop": stop}, monkeypatch)
    assert wake.calls == 0
    assert wake_events == []
    assert stop.calls > 0
    assert stop_events == ["stop"]
    assert not listener.models_resident()
