"""#201: the wake mic must not lose audio silently.

The robot's capture device is an ALSA dsnoop with a 1024-frame (64 ms)
slave buffer; PortAudio cannot open it with more than 48 ms latency. When
the listener thread stalls longer than that, the driver drops input and
``stream.read`` reports ``overflowed=True``. That flag used to be ignored.
"""

import logging

from reachy_subconscious_expression_app.wakewords.listener import WakeWordListener
from tests.unit.wakewords.test_listener_arm_hot_loop_88 import (
    _FakeMicroDetector,
    _run_loop_with_fake_audio,
)


def test_overflowed_reads_are_counted_and_logged(monkeypatch, caplog):
    lst = WakeWordListener(["okay_nabu"], on_detected=lambda *a: None)
    caplog.set_level(logging.WARNING)
    _run_loop_with_fake_audio(
        lst, {"okay_nabu": _FakeMicroDetector(0.0)}, monkeypatch,
        n_frames=6, overflow_frames=(2, 3),
    )
    assert lst.overflow_count == 2
    msgs = [r.getMessage() for r in caplog.records
            if "overflow" in r.getMessage()]
    assert msgs, "an overflowed read must be logged, not ignored"
    assert any("dropped" in m for m in msgs)


def test_clean_reads_log_no_overflow(monkeypatch, caplog):
    lst = WakeWordListener(["okay_nabu"], on_detected=lambda *a: None)
    caplog.set_level(logging.WARNING)
    _run_loop_with_fake_audio(
        lst, {"okay_nabu": _FakeMicroDetector(0.0)}, monkeypatch, n_frames=4,
    )
    assert lst.overflow_count == 0
    assert not [r for r in caplog.records if "overflow" in r.getMessage()]
