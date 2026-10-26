"""Test-only mic injection (flag-gated WAV spool feeding wake word + conversation)."""

import logging
import os
import wave

import numpy as np
import pytest

from reachy_subconscious_expression_app.audio import mic_inject as mi

RATE = 16000


def _wav(path, samples, rate=RATE, channels=1, width=2):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(channels)
        w.setsampwidth(width)
        w.setframerate(rate)
        w.writeframes(np.asarray(samples, dtype=np.int16).tobytes())


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


@pytest.fixture
def spool(tmp_path):
    d = tmp_path / "inject"
    d.mkdir(mode=0o700)
    return d


def _inj(spool, clock):
    return mi.MicInjector(str(spool), clock=clock, poll_s=0.0)


def test_off_by_default_passes_mic_through(monkeypatch):
    monkeypatch.delenv(mi.ENV_DIR, raising=False)
    mi.reset_for_tests()
    block = np.arange(160, dtype=np.int16)
    out = mi.mix("wake", block)
    assert out is block
    assert mi.active() is False


def test_enabled_logs_loud_warning(spool, monkeypatch, caplog):
    monkeypatch.setenv(mi.ENV_DIR, str(spool))
    mi.reset_for_tests()
    with caplog.at_level(logging.WARNING):
        assert mi.active() is True
    assert any("TEST MIC INJECTION ACTIVE" in r.getMessage() for r in caplog.records)


def test_unsafe_dir_is_refused_loudly(tmp_path, monkeypatch, caplog):
    d = tmp_path / "open"
    d.mkdir()
    os.chmod(d, 0o777)
    monkeypatch.setenv(mi.ENV_DIR, str(d))
    mi.reset_for_tests()
    with caplog.at_level(logging.ERROR):
        assert mi.active() is False
    assert any("DISABLED" in r.getMessage() for r in caplog.records)


def test_missing_dir_is_refused_loudly(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv(mi.ENV_DIR, str(tmp_path / "nope"))
    mi.reset_for_tests()
    with caplog.at_level(logging.ERROR):
        assert mi.active() is False
    assert any("DISABLED" in r.getMessage() for r in caplog.records)


def test_clip_replaces_mic_and_is_consumed(spool):
    clk = Clock()
    inj = _inj(spool, clk)
    clip = np.full(480, 1000, dtype=np.int16)
    _wav(spool / "a.wav", clip)
    real = np.full(160, 7, dtype=np.int16)
    # first read after the drop: block ends "now" == clip start, so the
    # clip begins at the end of this block -> nothing yet
    out0 = inj.mix("wake", real)
    assert not (spool / "a.wav").exists()  # consumed from the spool
    got = [out0]
    for _ in range(4):
        clk.t += 0.01
        got.append(inj.mix("wake", real))
    cat = np.concatenate(got)
    assert int((cat == 1000).sum()) == 480  # every clip sample, exactly once
    assert (cat[-160:] == 7).all()  # back to the real mic afterwards


def test_two_consumers_each_get_the_clip_in_real_time(spool):
    clk = Clock()
    inj = _inj(spool, clk)
    _wav(spool / "a.wav", np.full(1600, 500, dtype=np.int16))  # 100 ms
    real = np.zeros(160, dtype=np.int16)
    inj.mix("wake", real)
    w = c = 0
    for _ in range(12):
        clk.t += 0.01
        w += int((inj.mix("wake", real) == 500).sum())
        c += int((inj.mix("conv", real) == 500).sum())
    assert w == 1600
    assert 1400 <= c <= 1600  # conv joined one block late: aligned to wall time


def test_late_consumer_does_not_replay_finished_clip(spool):
    clk = Clock()
    inj = _inj(spool, clk)
    _wav(spool / "wake.wav", np.full(1600, 500, dtype=np.int16))
    real = np.zeros(160, dtype=np.int16)
    inj.mix("wake", real)
    clk.t += 1.0  # conversation starts after the wake clip ended
    assert (inj.mix("conv", real) == 0).all()


def test_clips_queue_back_to_back(spool):
    clk = Clock()
    inj = _inj(spool, clk)
    _wav(spool / "1.wav", np.full(320, 1, dtype=np.int16))
    _wav(spool / "2.wav", np.full(320, 2, dtype=np.int16))
    real = np.zeros(160, dtype=np.int16)
    got = [inj.mix("wake", real)]
    for _ in range(6):
        clk.t += 0.01
        got.append(inj.mix("wake", real))
    cat = np.concatenate(got)
    assert int((cat == 1).sum()) == 320 and int((cat == 2).sum()) == 320
    assert np.flatnonzero(cat == 1).max() < np.flatnonzero(cat == 2).min()


def test_wrong_format_rejected_loudly(spool, caplog):
    inj = _inj(spool, Clock())
    _wav(spool / "bad.wav", np.zeros(320, dtype=np.int16), rate=44100)
    with caplog.at_level(logging.ERROR):
        out = inj.mix("wake", np.full(160, 3, dtype=np.int16))
    assert (out == 3).all()
    assert (spool / "bad.wav.rejected").exists()
    assert any("rejected" in r.getMessage() for r in caplog.records)


def test_each_clip_logs_warning(spool, caplog):
    inj = _inj(spool, Clock())
    _wav(spool / "q1.wav", np.zeros(320, dtype=np.int16))
    with caplog.at_level(logging.WARNING):
        inj.mix("wake", np.zeros(160, dtype=np.int16))
    assert any(
        "TEST MIC INJECTION" in r.getMessage() and "q1.wav" in r.getMessage()
        for r in caplog.records
    )


def test_non_wav_and_partial_files_ignored(spool):
    inj = _inj(spool, Clock())
    (spool / "q1.wav.part").write_bytes(b"xx")
    (spool / "notes.txt").write_text("x")
    out = inj.mix("wake", np.full(160, 4, dtype=np.int16))
    assert (out == 4).all()
    assert (spool / "q1.wav.part").exists() and (spool / "notes.txt").exists()


def test_internal_error_never_reaches_the_mic_loop(spool, monkeypatch, caplog):
    inj = _inj(spool, Clock())

    def boom(*_a):
        raise RuntimeError("x")

    monkeypatch.setattr(inj, "_poll", boom)
    block = np.full(160, 9, dtype=np.int16)
    with caplog.at_level(logging.ERROR):
        out = inj.mix("wake", block)
    assert out is block
    assert any("mix failed" in r.getMessage() for r in caplog.records)


def test_clip_that_cannot_be_removed_is_not_played_or_replayed(
    spool, monkeypatch, caplog
):
    clk = Clock()
    inj = _inj(spool, clk)
    _wav(spool / "a.wav", np.full(320, 1000, dtype=np.int16))

    def no_remove(_p):
        raise PermissionError("ro")

    monkeypatch.setattr(mi.os, "remove", no_remove)
    real = np.zeros(160, dtype=np.int16)
    got = []
    with caplog.at_level(logging.ERROR):
        for _ in range(4):
            got.append(inj.mix("wake", real))
            clk.t += 0.01
    assert not (np.concatenate(got) == 1000).any()
    assert any("could not remove" in r.getMessage() for r in caplog.records)
