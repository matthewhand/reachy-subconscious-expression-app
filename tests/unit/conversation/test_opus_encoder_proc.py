"""Pipecat mic Opus encode in a child process (REACHY_PIPECAT_OPUS_PROC).

Live #215 runs: the mic send thread sent 1.6-4.0 s of every 5 s while the
guardian process load reached 6.6. The encoder moves to its own process so
its CPU no longer contends for the guardian's GIL; PCM goes in and packets
come back over pipes. Off in code; a bad flag or a dead child raises.
"""

from __future__ import annotations

import fractions
import sys
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import opus_proc


def _frame(pts: int):
    from av import AudioFrame
    t = (np.arange(960) + pts) / 48000.0
    pcm = (np.sin(2 * np.pi * 440 * t) * 6000).astype(np.int16).reshape(1, -1)
    f = AudioFrame.from_ndarray(pcm, format="s16", layout="mono")
    f.sample_rate = 48000
    f.pts = pts
    f.time_base = fractions.Fraction(1, 48000)
    return f


def test_flag_defaults_off(monkeypatch):
    monkeypatch.delenv(opus_proc.ENV, raising=False)
    assert opus_proc.enabled() is False


def test_flag_on(monkeypatch):
    monkeypatch.setenv(opus_proc.ENV, "1")
    assert opus_proc.enabled() is True


def test_bad_flag_raises(monkeypatch):
    monkeypatch.setenv(opus_proc.ENV, "yes")
    with pytest.raises(ValueError):
        opus_proc.enabled()


def test_child_matches_inline_encoder():
    from aiortc.codecs.opus import OpusEncoder
    inline = OpusEncoder()
    enc = opus_proc.OpusEncoderProcess()
    enc.start()
    try:
        assert enc.pid != 0 and enc.alive()
        for i in range(5):
            want = inline.encode(_frame(i * 960))
            got = enc.encode(_frame(i * 960))
            assert got[1] == want[1]
            assert [len(p) > 0 for p in got[0]] == [len(p) > 0 for p in want[0]]
            assert len(got[0]) == len(want[0])
    finally:
        enc.stop()
    assert not enc.alive()


def test_dead_child_raises_no_fallback():
    enc = opus_proc.OpusEncoderProcess()
    enc.start()
    enc._proc.kill()
    enc._proc.wait()
    with pytest.raises(RuntimeError, match="opus encoder process"):
        enc.encode(_frame(0))


def test_install_from_env_off_does_nothing(monkeypatch):
    monkeypatch.delenv(opus_proc.ENV, raising=False)
    assert opus_proc.install_from_env() is None
    assert opus_proc.get_active() is None


def test_install_from_env_on_starts_child_and_logs(monkeypatch, caplog):
    monkeypatch.setenv(opus_proc.ENV, "1")
    caplog.set_level("INFO")
    enc = opus_proc.install_from_env()
    try:
        assert enc is opus_proc.get_active() and enc.alive()
        assert "opus encoder process started" in caplog.text
    finally:
        opus_proc.uninstall()
    assert opus_proc.get_active() is None


def test_new_encoder_requires_installed_child_when_on(monkeypatch):
    monkeypatch.setenv(opus_proc.ENV, "1")
    opus_proc.uninstall()
    with pytest.raises(RuntimeError, match="not started"):
        opus_proc.encoder_for_track()


def test_track_uses_child_encoder_when_on(monkeypatch):
    monkeypatch.setenv(opus_proc.ENV, "1")
    enc = opus_proc.install_from_env()
    try:
        assert opus_proc.encoder_for_track() is enc
    finally:
        opus_proc.uninstall()


def test_track_off_uses_none(monkeypatch):
    monkeypatch.delenv(opus_proc.ENV, raising=False)
    assert opus_proc.encoder_for_track() is None


def test_folded_app_run_installs_before_connecting(monkeypatch):
    from reachy_subconscious_expression_app import folded_app as fa
    calls = []
    monkeypatch.setattr(fa, "wait_for_daemon", lambda ev: None)
    monkeypatch.setattr(fa, "ensure_media_acquired", lambda: None)
    monkeypatch.setattr(opus_proc, "install_from_env", lambda: calls.append("opus"))
    from reachy_subconscious_expression_app.core import sdk_ws_options
    monkeypatch.setattr(sdk_ws_options, "install_from_env", lambda: None)

    def boom():
        calls.append("connect")
        raise RuntimeError("no robot in tests")
    monkeypatch.setitem(sys.modules, "reachy_mini", types.SimpleNamespace(ReachyMini=boom))
    monkeypatch.setattr(fa, "motor_lock", lambda name: __import__("contextlib").nullcontext())
    assert fa.FoldedApp().run() == 2
    assert calls == ["opus", "connect"]


def test_folded_app_run_bad_flag_fails_loudly(monkeypatch):
    from reachy_subconscious_expression_app import folded_app as fa
    monkeypatch.setattr(fa, "wait_for_daemon", lambda ev: None)
    monkeypatch.setattr(fa, "ensure_media_acquired", lambda: None)
    monkeypatch.setenv(opus_proc.ENV, "maybe")
    with pytest.raises(ValueError):
        fa.FoldedApp().run()


def test_unknown_op_kills_child_and_parent_raises():
    enc = opus_proc.OpusEncoderProcess()
    enc.start()
    with pytest.raises(RuntimeError, match="opus encoder process"):
        enc._call(opus_proc._REQ.pack(b"X", 0, 0, 0))
    enc._proc.wait(5)
    assert not enc.alive()


def test_child_uses_env_tuning(monkeypatch):
    """Live .env sets non-default Opus tuning; the child must honour it."""
    monkeypatch.setenv("REACHY_PIPECAT_OPUS_COMPLEXITY", "2")
    enc = opus_proc.OpusEncoderProcess()
    enc.start()
    try:
        got = [enc.encode(_frame(i * 960)) for i in range(3)]
        assert any(p for p, _ in got)
    finally:
        enc.stop()
