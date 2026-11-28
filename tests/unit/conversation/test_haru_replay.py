"""Fixture replay through the app's Haru client (issue #273): no microphone."""

from __future__ import annotations

import json

import numpy as np

from reachy_subconscious_expression_app.conversation import haru_replay as hr

from test_haru_client import FakeHaru  # noqa: E402
from websockets.asyncio.server import serve


def test_overlap_finds_audible_reply_while_input_still_audible():
    send_t = [0.0, 133.0, 266.0, 400.0]
    sent_rms = [500.0, 500.0, 500.0, 0.0]
    recv_t = [50.0, 180.0, 310.0, 450.0, 590.0]
    recv_rms = [0.0, 0.0, 800.0, 900.0, 0.0]
    pairs = hr.overlap_pairs(send_t, sent_rms, recv_t, recv_rms)
    # output frame k+1 answers input frame k; both above RMS 100
    assert [(p["input_frame"], p["output_frame"]) for p in pairs] == [(1, 2), (2, 3)]
    assert pairs[0] == {"input_frame": 1, "input_sent_ms": 133.0,
                        "output_frame": 2, "output_ms": 310.0,
                        "input_rms": 500.0, "output_rms": 800.0}


async def test_replay_writes_trace_and_wav(tmp_path):
    fake = FakeHaru()
    pcm = (np.sin(np.arange(3200 * 6) / 7.0) * 3000).astype("<i2").tobytes()
    fx = tmp_path / "fx.pcm"
    fx.write_bytes(pcm)
    async with serve(fake.handler, "127.0.0.1", 0) as srv:
        port = srv.sockets[0].getsockname()[1]
        out = await hr.replay(f"ws://127.0.0.1:{port}/v1/dialogue", fx, tmp_path / "run",
                              realtime=False, trailing_silence_s=0.4)
    trace = json.loads((tmp_path / "run" / "trace.json").read_text())
    assert (tmp_path / "run" / "reply.wav").exists()
    assert trace["summary"]["sent_frames"] == 6 + 3
    assert trace["summary"]["recv_frames"] >= 7
    assert trace["summary"]["first_audible_ms"] is not None
    assert out["end"]["type"] == "end"
    assert trace["overlap_pairs"]
