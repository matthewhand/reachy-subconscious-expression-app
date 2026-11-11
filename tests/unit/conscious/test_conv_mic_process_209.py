"""#209: the conv mic pump can run in a separate process (flag, default off).

The reader thread in conv_mic_pump still competes with the conv asyncio loop
for the GIL. With REACHY_CONV_MIC_PROCESS=1 the mic source runs in a spawned
child process and frames arrive over a pipe watched by loop.add_reader, so the
guardian process runs no mic reader thread at all. Failures are loud.
"""

from __future__ import annotations

import asyncio
import threading
import types

import numpy as np
import pytest

from reachy_subconscious_expression_app.conscious import conv_mic_pump as mp
from reachy_subconscious_expression_app.conscious import conv_mic_process as cmp

SYNTH = "reachy_subconscious_expression_app.conscious.conv_mic_process:synthetic_source"


@pytest.mark.parametrize("raw,want", [(None, False), ("", False), ("0", False), ("1", True)])
def test_flag_defaults_off(monkeypatch, raw, want):
    if raw is None:
        monkeypatch.delenv(cmp.ENV, raising=False)
    else:
        monkeypatch.setenv(cmp.ENV, raw)
    assert cmp.enabled() is want


def test_bad_flag_fails_loudly(monkeypatch):
    monkeypatch.setenv(cmp.ENV, "yes")
    with pytest.raises(ValueError):
        cmp.enabled()


def test_source_spec_required_and_validated(monkeypatch):
    monkeypatch.delenv(cmp.SOURCE_ENV, raising=False)
    with pytest.raises(ValueError):
        cmp.source_spec()
    monkeypatch.setenv(cmp.SOURCE_ENV, "no_colon_here")
    with pytest.raises(ValueError):
        cmp.source_spec()
    monkeypatch.setenv(cmp.SOURCE_ENV, SYNTH)
    assert cmp.source_spec() == SYNTH


def test_frames_cross_the_process_boundary_in_order():
    async def scenario():
        pump = cmp.ProcessMicPump(SYNTH, asyncio.get_running_loop())
        pump.start()
        try:
            frames = []
            while len(frames) < 10:
                f = await pump.get(timeout=5)
                assert f is not None
                frames.append(f)
            names = {t.name for t in threading.enumerate()}
            return frames, names, pump.child_pid
        finally:
            pump.stop()

    frames, names, pid = asyncio.run(scenario())
    assert pid is not None
    assert all(f.shape == (320, 2) and f.dtype == np.float32 for f in frames)
    seq = [float(f[0, 0]) for f in frames]
    assert seq == sorted(seq) and len(set(seq)) == 10
    assert mp.READER_THREAD_NAME not in names


def test_child_failure_is_loud_not_silent():
    async def scenario():
        pump = cmp.ProcessMicPump(
            "reachy_subconscious_expression_app.conscious.conv_mic_process:does_not_exist",
            asyncio.get_running_loop())
        pump.start()
        try:
            for _ in range(100):
                await pump.get(timeout=0.2)
        finally:
            pump.stop()

    with pytest.raises(RuntimeError, match="conv mic process"):
        asyncio.run(scenario())


def test_record_loop_uses_process_pump_when_flag_on(monkeypatch):
    monkeypatch.setenv(cmp.ENV, "1")
    monkeypatch.setenv(cmp.SOURCE_ENV, SYNTH)

    class Media:
        called = 0

        def get_input_audio_samplerate(self):
            return 16000

        def get_audio_sample(self):
            Media.called += 1
            return None

    got = []

    class Handler:
        async def receive(self, fr):
            got.append(fr)
            if len(got) >= 5:
                stream._stop_event.set()

    stream = types.SimpleNamespace(_robot=types.SimpleNamespace(media=Media()),
                                   handler=Handler(), _stop_event=threading.Event())
    asyncio.run(asyncio.wait_for(mp.nonblocking_record_loop(stream), 20))
    assert len(got) >= 5 and all(r == 16000 for r, _ in got)
    assert Media.called == 0


def test_encode_rejects_3d_frames():
    with pytest.raises(ValueError):
        cmp.encode(np.zeros((2, 2, 2), dtype=np.float32))


def test_malformed_frame_fails_loudly():
    async def scenario():
        loop = asyncio.get_running_loop()
        pump = cmp.ProcessMicPump("x:y", loop)

        class Conn:
            n = 0
            def poll(self):
                Conn.n += 1
                return Conn.n == 1
            def recv_bytes(self):
                return b"\x01"
        pump._conn = Conn()
        pump._on_readable()
        await pump.get(0.01)

    with pytest.raises(RuntimeError, match="bad frame"):
        asyncio.run(scenario())
