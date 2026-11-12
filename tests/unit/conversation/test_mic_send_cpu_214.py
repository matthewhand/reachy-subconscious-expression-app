"""#214: cut the Pipecat mic send CPU and cap the wake pre-roll catch-up.

Live 41433e0 (r207-185912): Opus encode mean ~15 ms / 20 ms frame in the
send thread, and the wake pre-roll catch-up ran 61 s at 3x. Each knob is
behind its own strict .env flag; unset keeps today's behaviour.
"""

from __future__ import annotations

import asyncio
import logging

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import mic_send_tuning as mst


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for k in (mst.ENV_COMPLEXITY, mst.ENV_FRAME_MS, mst.ENV_INPUT_16K, mst.ENV_CATCHUP_MAX_S):
        monkeypatch.delenv(k, raising=False)


# ---- flags -------------------------------------------------------------

def test_defaults_keep_todays_behaviour():
    s = mst.settings()
    assert s.complexity is None and s.frame_ms == 20 and s.input_16k is False
    assert s.catchup_max_s is None
    assert s.is_default_encoder()


@pytest.mark.parametrize("env,val", [
    (mst.ENV_COMPLEXITY, "11"), (mst.ENV_COMPLEXITY, "-1"), (mst.ENV_COMPLEXITY, "low"),
    (mst.ENV_FRAME_MS, "30"), (mst.ENV_FRAME_MS, "10"), (mst.ENV_FRAME_MS, "x"),
    (mst.ENV_INPUT_16K, "yes"), (mst.ENV_INPUT_16K, "2"),
    (mst.ENV_CATCHUP_MAX_S, "0"), (mst.ENV_CATCHUP_MAX_S, "-3"), (mst.ENV_CATCHUP_MAX_S, "nan"),
    (mst.ENV_CATCHUP_MAX_S, "soon"),
    # review: non-ASCII digits pass str.isdigit() but must still fail with the named error
    (mst.ENV_COMPLEXITY, "\u00b2"), (mst.ENV_FRAME_MS, "\u0662\u0660"), (mst.ENV_COMPLEXITY, "+2"),
])
def test_bad_values_fail_loudly(monkeypatch, env, val):
    monkeypatch.setenv(env, val)
    with pytest.raises(ValueError, match=env):
        mst.settings()


def test_valid_values_parse(monkeypatch):
    monkeypatch.setenv(mst.ENV_COMPLEXITY, "2")
    monkeypatch.setenv(mst.ENV_FRAME_MS, "40")
    monkeypatch.setenv(mst.ENV_INPUT_16K, "1")
    monkeypatch.setenv(mst.ENV_CATCHUP_MAX_S, "4.5")
    s = mst.settings()
    assert (s.complexity, s.frame_ms, s.input_16k, s.catchup_max_s) == (2, 40, True, 4.5)
    assert not s.is_default_encoder()


# ---- catch-up cap ------------------------------------------------------

def test_catchup_cap_off_never_expires():
    c = mst.CatchupCap(None)
    c.start(100.0)
    assert c.expired(10_000.0) is False


def test_catchup_cap_expires_after_limit():
    c = mst.CatchupCap(3.0)
    assert c.expired(100.0) is False      # not started
    c.start(100.0)
    assert c.expired(102.9) is False
    assert c.expired(103.0) is True
    c.stop()
    assert c.expired(200.0) is False


# ---- encoder -------------------------------------------------------------

def _frame48(i: int, value: int = 1000):
    av = pytest.importorskip("av")
    up = np.repeat(np.full(320, value, dtype=np.int16), 3)
    f = av.AudioFrame.from_ndarray(up.reshape(1, -1), format="s16", layout="mono")
    f.sample_rate = 48000
    f.pts = i * 960
    return f


def _encode(enc, n):
    out = []
    for i in range(n):
        payloads, ts = enc.encode(_frame48(i, 1000 + 37 * i))
        for k, p in enumerate(payloads):
            out.append((ts + k * 960, len(p)))
    return out


def test_tuned_encoder_complexity_passes_option_and_emits_one_packet_per_frame():
    pytest.importorskip("av")
    enc = mst.MicOpusEncoder(complexity=2, frame_ms=20, input_16k=False)
    assert enc.codec.options.get("compression_level") == "2"
    out = _encode(enc, 10)
    assert len(out) >= 8
    ts = [t for t, _ in out]
    assert all(b - a == 960 for a, b in zip(ts, ts[1:]))


def test_tuned_encoder_40ms_frames_halve_packets_and_step_rtp_clock():
    pytest.importorskip("av")
    enc = mst.MicOpusEncoder(complexity=None, frame_ms=40, input_16k=False)
    out = _encode(enc, 20)
    assert 8 <= len(out) <= 10
    ts = [t for t, _ in out]
    assert all(b - a == 1920 for a, b in zip(ts, ts[1:])), ts


def test_tuned_encoder_16k_input_keeps_48k_rtp_clock():
    pytest.importorskip("av")
    enc = mst.MicOpusEncoder(complexity=2, frame_ms=20, input_16k=True)
    assert enc.codec.sample_rate == 16000
    out = _encode(enc, 10)
    ts = [t for t, _ in out]
    assert len(out) >= 8
    assert all(b - a == 960 for a, b in zip(ts, ts[1:])), ts


def test_new_encoder_default_is_aiortcs():
    pytest.importorskip("aiortc")
    from aiortc.codecs.opus import OpusEncoder
    assert type(mst.new_encoder(mst.settings())) is OpusEncoder


def test_new_encoder_tuned_when_flagged(monkeypatch):
    pytest.importorskip("av")
    monkeypatch.setenv(mst.ENV_COMPLEXITY, "0")
    assert isinstance(mst.new_encoder(mst.settings()), mst.MicOpusEncoder)


# ---- track integration (aiortc on the robot) --------------------------------

def test_track_caps_preroll_catchup_and_drops_stale_backlog(monkeypatch, caplog):
    pytest.importorskip("aiortc")
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc

    monkeypatch.setenv(mst.ENV_CATCHUP_MAX_S, "0.5")
    t = [100.0]
    monkeypatch.setattr(pc.time, "monotonic", lambda: t[0])

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(pc.asyncio, "sleep", _no_sleep)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        # 8 s of wake pre-roll at 16 kHz
        q.put_nowait(pc.MicPreroll(np.ones(16000 * 8, dtype=np.int16).tobytes()))
        await track.next_frame()
        assert track._catchup is True
        t[0] += 0.6                      # catch-up has run past the cap
        with caplog.at_level(logging.WARNING, logger=pc.logger.name):
            await track.next_frame()
        assert track._catchup is False
        assert track._pending.size <= pc.MIC_MAX_PENDING
        assert "catch-up capped" in caplog.text
        # review: the cap fires once per catch-up, not on every later frame
        q.put_nowait(np.ones(320, dtype=np.int16).tobytes())
        with caplog.at_level(logging.WARNING, logger=pc.logger.name):
            for _ in range(5):
                await track.next_frame()
        assert caplog.text.count("catch-up capped") == 1
        assert track._catchup_cap.expired(t[0] + 100) is False

    asyncio.run(go())


def test_track_without_cap_keeps_catching_up(monkeypatch):
    pytest.importorskip("aiortc")
    from reachy_subconscious_expression_app.conversation import pipecat_client as pc

    t = [100.0]
    monkeypatch.setattr(pc.time, "monotonic", lambda: t[0])

    async def _no_sleep(_):
        return None
    monkeypatch.setattr(pc.asyncio, "sleep", _no_sleep)

    async def go():
        q = asyncio.Queue()
        track = pc._new_mic_track(q)
        q.put_nowait(pc.MicPreroll(np.ones(16000 * 8, dtype=np.int16).tobytes()))
        await track.next_frame()
        t[0] += 60.0
        await track.next_frame()
        assert track._catchup is True

    asyncio.run(go())
