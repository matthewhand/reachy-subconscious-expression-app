"""Keep speech in the Pipecat mic backlog (flag, off by default).

Live r215-101617: the wake pre-roll catch-up cap dropped 5414 ms of
speech (Q0 never reached the server) and the lag cap dropped 11.8 s of
speech in 60 s. With REACHY_PIPECAT_KEEP_SPEECH_BACKLOG=1 only quiet
frames (plain RMS, no VAD) are dropped; speech is sent at the catch-up
rate, bounded only by REACHY_PIPECAT_SPEECH_BACKLOG_MAX_S, which logs a
loud warning when it bites.
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import mic_send_tuning as mst

R = 48000
LOUD, QUIET = 6000, 100


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in (mst.ENV_COMPLEXITY, mst.ENV_FRAME_MS, mst.ENV_INPUT_16K, mst.ENV_CATCHUP_MAX_S,
              mst.ENV_KEEP_SPEECH, mst.ENV_SPEECH_MAX_S):
        monkeypatch.delenv(k, raising=False)


def _seg(value: int, seconds: float) -> np.ndarray:
    return np.full(int(seconds * R), value, dtype=np.int16)


# ---- flags -------------------------------------------------------------

def test_flag_off_by_default():
    s = mst.settings()
    assert s.keep_speech is False
    assert s.speech_max_s == mst.SPEECH_MAX_S_DEFAULT


def test_flag_on_with_ceiling(monkeypatch):
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    monkeypatch.setenv(mst.ENV_SPEECH_MAX_S, "8.5")
    s = mst.settings()
    assert s.keep_speech is True and s.speech_max_s == 8.5


@pytest.mark.parametrize("env,val", [
    (mst.ENV_KEEP_SPEECH, "yes"), (mst.ENV_KEEP_SPEECH, "2"), (mst.ENV_KEEP_SPEECH, "true"),
    (mst.ENV_SPEECH_MAX_S, "1"), (mst.ENV_SPEECH_MAX_S, "31"), (mst.ENV_SPEECH_MAX_S, "nan"),
    (mst.ENV_SPEECH_MAX_S, "inf"), (mst.ENV_SPEECH_MAX_S, "lots"),
])
def test_bad_values_fail_loudly(monkeypatch, env, val):
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    monkeypatch.setenv(env, val)
    with pytest.raises(ValueError, match=env):
        mst.settings()


def test_ceiling_without_flag_fails_loudly(monkeypatch):
    monkeypatch.setenv(mst.ENV_SPEECH_MAX_S, "8")
    with pytest.raises(ValueError, match=mst.ENV_KEEP_SPEECH):
        mst.settings()


# ---- pure trim -----------------------------------------------------------

def _pc():
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc
    return pc


def test_trim_keeps_all_speech_under_the_ceiling():
    pc = _pc()
    sp = _seg(LOUD, 5.0)
    kept, q, dropped = pc.trim_backlog_keep_speech(sp, 12 * R)
    assert (q, dropped) == (0, 0) and np.array_equal(kept, sp)


def test_trim_drops_quiet_lead_but_keeps_guard_and_speech():
    pc = _pc()
    sp = _seg(LOUD, 1.0)
    kept, q, dropped = pc.trim_backlog_keep_speech(np.concatenate([_seg(QUIET, 4.0), sp]), 12 * R)
    assert dropped == 0 and q > 0
    assert np.count_nonzero(kept == LOUD) == sp.size
    guard = int(pc.MIC_PREROLL_S * R)
    assert kept.size >= sp.size + guard


def test_trim_shrinks_long_pause_between_words_without_touching_words():
    pc = _pc()
    a, b = _seg(LOUD, 1.0), _seg(LOUD + 1, 1.0)
    kept, q, dropped = pc.trim_backlog_keep_speech(np.concatenate([a, _seg(QUIET, 3.0), b]), 12 * R)
    assert dropped == 0 and q > 0
    assert np.count_nonzero(kept == LOUD) == a.size
    assert np.count_nonzero(kept == LOUD + 1) == b.size
    first_b = int(np.flatnonzero(kept == LOUD + 1)[0])
    last_a = int(np.flatnonzero(kept == LOUD)[-1])
    assert last_a < first_b  # order kept


def test_quiet_only_backlog_shrinks_to_the_quiet_ceiling():
    pc = _pc()
    kept, q, dropped = pc.trim_backlog_keep_speech(_seg(QUIET, 4.0), 12 * R)
    assert dropped == 0 and kept.size <= pc.MIC_MAX_PENDING and q == 4 * R - kept.size


def test_absolute_ceiling_drops_oldest_speech_and_reports_it():
    pc = _pc()
    old, new = _seg(LOUD, 2.0), _seg(LOUD + 1, 4.0)
    kept, q, dropped = pc.trim_backlog_keep_speech(np.concatenate([old, new]), 4 * R)
    assert kept.size == 4 * R and dropped == 2 * R
    assert np.array_equal(kept, new)


# ---- track ---------------------------------------------------------------

def _patch_clock(monkeypatch, pc):
    t = [100.0]
    monkeypatch.setattr(pc.time, "monotonic", lambda: t[0])

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(pc.asyncio, "sleep", _no_sleep)
    return t


def test_track_cap_expiry_keeps_speech_when_flagged(monkeypatch, caplog):
    pytest.importorskip("aiortc")
    pc = _pc()
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    monkeypatch.setenv(mst.ENV_CATCHUP_MAX_S, "0.5")
    t = _patch_clock(monkeypatch, pc)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        q.put_nowait(pc.MicPreroll(np.full(16000 * 8, LOUD, dtype=np.int16).tobytes()))
        await track.next_frame()
        before = track._pending.size
        t[0] += 0.6
        with caplog.at_level(logging.WARNING, logger=pc.logger.name):
            await track.next_frame()
        assert track._pending.size == before - pc.MIC_FRAME  # nothing dropped
        assert track._catchup is True
        assert "dropped" not in caplog.text  # no speech (or any backlog) dropped
        assert "SPEECH BACKLOG CEILING" not in caplog.text

    asyncio.run(go())


def test_track_live_speech_burst_is_sent_fast_not_trimmed(monkeypatch):
    pytest.importorskip("aiortc")
    pc = _pc()
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    _patch_clock(monkeypatch, pc)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        await track.next_frame()
        for _ in range(100):  # 2 s of 16 kHz speech arrives in one burst
            q.put_nowait(np.full(320, LOUD, dtype=np.int16).tobytes())
        await track.next_frame()
        assert track._pending.size == 2 * R - pc.MIC_FRAME
        assert track._catchup is True

    asyncio.run(go())


def test_track_ceiling_logs_loud_warning(monkeypatch, caplog):
    pytest.importorskip("aiortc")
    pc = _pc()
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    monkeypatch.setenv(mst.ENV_SPEECH_MAX_S, "2")
    _patch_clock(monkeypatch, pc)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        await track.next_frame()
        for _ in range(200):  # 4 s burst > 2 s ceiling
            q.put_nowait(np.full(320, LOUD, dtype=np.int16).tobytes())
        with caplog.at_level(logging.WARNING, logger=pc.logger.name):
            await track.next_frame()
        assert track._pending.size <= 2 * R
        assert "SPEECH BACKLOG CEILING" in caplog.text

    asyncio.run(go())


def test_flag_off_keeps_legacy_trim(monkeypatch):
    pytest.importorskip("aiortc")
    pc = _pc()
    _patch_clock(monkeypatch, pc)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        await track.next_frame()
        for _ in range(100):
            q.put_nowait(np.full(320, LOUD, dtype=np.int16).tobytes())
        await track.next_frame()
        assert track._pending.size <= pc.MIC_HARD_MAX_PENDING
        assert track._catchup is False

    asyncio.run(go())


def test_track_lag_just_over_quiet_ceiling_never_uses_legacy_trim(monkeypatch):
    """Review fix: after a quiet-only trim, a small speech burst that lands
    between the quiet ceiling and the amortised re-scan point must not fall
    through to the legacy lag cap (which drops speech)."""
    pytest.importorskip("aiortc")
    pc = _pc()
    monkeypatch.setenv(mst.ENV_KEEP_SPEECH, "1")
    _patch_clock(monkeypatch, pc)

    def _legacy(_pending):
        raise AssertionError("legacy trim_mic_backlog ran with the flag on")
    monkeypatch.setattr(pc, "trim_mic_backlog", _legacy)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        await track.next_frame()
        for _ in range(25):  # 0.5 s of room hum -> quiet-only trim
            q.put_nowait(np.full(320, QUIET, dtype=np.int16).tobytes())
        await track.next_frame()
        assert track._pending.size <= pc.MIC_MAX_PENDING
        assert track._catchup is False
        before = track._pending.size
        for _ in range(5):  # 0.1 s of speech
            q.put_nowait(np.full(320, LOUD, dtype=np.int16).tobytes())
        await track.next_frame()
        assert track._pending.size == before + 5 * 960 - pc.MIC_FRAME  # nothing dropped
        assert track._catchup is True  # sent at the catch-up rate

    asyncio.run(go())
