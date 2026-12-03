"""#306 — MJPEG generator runs off the event loop.

The camera MJPEG generator is a sync iterator with ``time.sleep(0.15)``. The
route wraps it in ``starlette.concurrency.iterate_in_threadpool`` so it never
blocks the event loop. This test proves the wrapper keeps the loop responsive
while a slow sync generator is consumed.
"""

from __future__ import annotations

import asyncio
import time

import pytest


def test_iterate_in_threadpool_keeps_loop_responsive():
    from starlette.concurrency import iterate_in_threadpool

    def slow_gen():
        for i in range(3):
            time.sleep(0.15)
            yield i

    async def consume():
        return [x async for x in iterate_in_threadpool(slow_gen())]

    async def ticker(stop: asyncio.Event):
        ticks = 0
        while not stop.is_set():
            ticks += 1
            await asyncio.sleep(0.02)
        return ticks

    async def main():
        stop = asyncio.Event()
        t = asyncio.create_task(ticker(stop))
        got = await consume()
        stop.set()
        ticks = await t
        return got, ticks

    got, ticks = asyncio.run(main())
    assert got == [0, 1, 2]
    # The 0.45 s of sleeps must not starve the loop: expect many ticks.
    assert ticks > 5, f"loop was blocked (only {ticks} ticks)"