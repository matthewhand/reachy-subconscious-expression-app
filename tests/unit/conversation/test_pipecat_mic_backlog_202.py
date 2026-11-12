"""The paced Pipecat mic track must not slow down as its backlog grows.

Live (run3p, py-spy on the conv loop): the loop was ~99% busy and its top
frame (23%) was PacedPcmTrack.recv re-copying the whole pending buffer for
every incoming mic chunk (np.concatenate). On the robot that costs 0.05 ms
at a 0.2 s backlog and 2.05 ms at 17 s, so a slow loop grows the backlog,
which slows the loop further, until the lag cap drops speech and ICE
consent goes unanswered (media drop ~40 s into the chat).
"""

from __future__ import annotations

import asyncio
import time

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc


def _chunk(value: int, n: int = 320) -> bytes:
    return np.full(n, value, dtype=np.int16).tobytes()


async def _absorb_cost(backlog_s: float, chunks: int = 200, reps: int = 5) -> float:
    """CPU time for one recv() that absorbs ``chunks`` queued mic chunks on
    top of ``backlog_s`` of pending audio (best of ``reps``)."""
    best = float("inf")
    for _ in range(reps):
        q: asyncio.Queue[bytes] = asyncio.Queue()
        track = pc._new_mic_track(q)
        await track.next_frame()
        if backlog_s:
            q.put_nowait(pc.MicPreroll(_chunk(8000, int(backlog_s * 16000))))
            await track.next_frame()
            assert track._catchup
        for _ in range(chunks):
            q.put_nowait(_chunk(1000))
        t = time.process_time()
        await track.next_frame()
        best = min(best, time.process_time() - t)
    return best


@pytest.mark.asyncio
async def test_absorbing_mic_chunks_does_not_slow_with_the_backlog():
    empty = await _absorb_cost(0)
    big = await _absorb_cost(12)
    assert big < 2.5 * empty + 0.001, (
        f"absorbing 200 chunks costs {big * 1e3:.2f} ms on a 12 s backlog vs "
        f"{empty * 1e3:.2f} ms on none: per-chunk work scales with the backlog"
    )


@pytest.mark.asyncio
async def test_samples_come_out_in_order_across_odd_chunk_sizes():
    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    await track.next_frame()
    sizes = [7, 321, 100, 1, 319, 640, 13]
    pcm = np.arange(sum(sizes), dtype=np.int16) + 1
    pos = 0
    for s in sizes:
        q.put_nowait(pcm[pos:pos + s].tobytes())
        pos += s
    want = np.repeat(pcm, 3)
    got = []
    for _ in range(want.size // pc.MIC_FRAME + 2):
        got.append((await track.next_frame()).to_ndarray().reshape(-1))
    out = np.concatenate(got)
    sent = out[out != 0]
    full = (want.size // pc.MIC_FRAME) * pc.MIC_FRAME
    assert np.array_equal(sent, want[:full]), "every whole frame sent in order"
    # The partial tail is kept (never padded with zeros mid-speech).
    q.put_nowait(np.full(pc.MIC_FRAME, 9, dtype=np.int16)[: pc.MIC_FRAME // 3].tobytes())
    tail = (await track.next_frame()).to_ndarray().reshape(-1)
    assert np.array_equal(tail[: want.size - full], want[full:])


@pytest.mark.asyncio
async def test_catchup_cap_still_drops_oldest_and_says_so(caplog):
    q: asyncio.Queue[bytes] = asyncio.Queue()
    track = pc._new_mic_track(q)
    await track.next_frame()
    over_s = 3
    total = pc.MIC_CATCHUP_MAX_PENDING // 3 + over_s * 16000
    pcm = (np.arange(total) % 30000 + 1).astype(np.int16)
    q.put_nowait(pc.MicPreroll(pcm.tobytes()))
    with caplog.at_level("WARNING", logger=pc.logger.name):
        first = (await track.next_frame()).to_ndarray().reshape(-1)
    assert "lag cap dropped 3000 ms of speech backlog" in caplog.text
    want = np.repeat(pcm, 3)[-pc.MIC_CATCHUP_MAX_PENDING:]
    assert np.array_equal(first, want[: pc.MIC_FRAME]), "the newest audio is kept"


def test_drop_front_exactly_to_a_chunk_boundary_leaves_no_stale_samples():
    # Amazon Q on #202: dropping exactly the rest of a chunk must pop it.
    f = pc._PcmFifo()
    f.push(np.array([1, 2, 3], dtype=np.int16))
    f.push(np.array([4, 5], dtype=np.int16))
    f.drop_front(1)
    f.drop_front(2)  # exactly the rest of the first chunk
    assert f.size == 2
    assert f.pop(2).tolist() == [4, 5]
    f.push(np.array([6, 7], dtype=np.int16))
    f.drop_front(2)
    assert f.size == 0 and f.take_all().size == 0
