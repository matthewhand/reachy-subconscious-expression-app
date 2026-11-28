"""Replay a PCM fixture through the app's Haru client and measure latency (issue #273).

No microphone: the fixture (raw mono PCM16 LE, 24 kHz) is cut into
3,200-sample frames and streamed in real time through ``HaruClient`` - the same
client the local pipeline uses - while replies are read concurrently.

    python -m reachy_subconscious_expression_app.conversation.haru_replay \\
        FIXTURE.pcm OUT_DIR [--url wss://.../v1/dialogue] [--ca-file CERT] \\
        [--trailing-silence 6] [--card]

``--url`` / ``--ca-file`` default to ``REACHY_HARU_URL`` / ``REACHY_HARU_CA_FILE``.
``--card`` sends Reachy's Haru card + steering (``haru_config``); without it
the start message carries only ``sample_rate`` (the runbook's default replay).
Writes ``trace.json`` (timestamped events, per-frame times, summary,
overlap pairs) and ``reply.wav``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import wave
from pathlib import Path
from typing import Any

from . import haru_client as hc

AUDIBLE = hc.AUDIBLE_RMS


def overlap_pairs(send_t, sent_rms, recv_t, recv_rms) -> list[dict[str, Any]]:
    """Input frame k and its answer, output frame k+1, both audible."""
    out = []
    for k in range(min(len(send_t), len(recv_t) - 1)):
        if sent_rms[k] > AUDIBLE and recv_rms[k + 1] > AUDIBLE:
            out.append({"input_frame": k, "input_sent_ms": send_t[k],
                        "output_frame": k + 1, "output_ms": recv_t[k + 1],
                        "input_rms": round(sent_rms[k], 1),
                        "output_rms": round(recv_rms[k + 1], 1)})
    return out


async def replay(url: str, fixture: Path, out_dir: Path, *, ca_file: str | None = None,
                 start_options: dict[str, Any] | None = None, realtime: bool = True,
                 trailing_silence_s: float = 0.0) -> dict[str, Any]:
    pcm = Path(fixture).read_bytes()
    frames = [pcm[i:i + hc.FRAME_BYTES] for i in range(0, len(pcm), hc.FRAME_BYTES)]
    frames = [f for f in frames if len(f) == hc.FRAME_BYTES]
    frames += [b"\x00\x00" * hc.FRAME_SAMPLES] * int(round(trailing_silence_s * hc.SAMPLE_RATE / hc.FRAME_SAMPLES))
    client = hc.HaruClient(url, start_options=start_options, ca_file=ca_file,
                           max_send_frames=len(frames) + 1,
                           max_recv_frames=len(frames) + 8)
    if not await client.start():
        raise SystemExit(f"haru start failed: {client.last_error}")
    audio = bytearray()

    async def drain() -> None:
        while client.ready or client._recv:
            item = await client.take_remote_pcm(timeout=0.2)
            if item is not None:
                audio.extend(item[1])

    reader = asyncio.create_task(drain())
    period = hc.FRAME_SAMPLES / hc.SAMPLE_RATE
    t_next = time.monotonic()
    for f in frames:
        client.feed_frame(f)
        if realtime:
            t_next += period
            await asyncio.sleep(max(0.0, t_next - time.monotonic()))
        else:
            await asyncio.sleep(0.01)
    # let the last answers arrive
    want = len(frames) + 1
    deadline = time.monotonic() + 3.0
    while client.trace.recv_frames < want and time.monotonic() < deadline and client.ready:
        await asyncio.sleep(0.02)
    end = await client.stop()
    reader.cancel()
    try:
        await reader
    except (asyncio.CancelledError, Exception):
        pass
    while client._recv:
        audio.extend(client._recv.popleft()[1])
    tr = client.trace
    pairs = overlap_pairs(tr.send_times, tr.sent_rms, tr.recv_times, tr.recv_rms)
    last_audible_in = max((tr.send_times[i] for i, r in enumerate(tr.sent_rms) if r > AUDIBLE), default=None)
    summary = tr.summary()
    summary.update({
        "input_frames": len(frames), "overlap_pair_count": len(pairs),
        "last_audible_input_sent_ms": last_audible_in,
        "texts": [e for e in tr.events if e.get("type") == "text" and str(e.get("text", "")).strip()],
    })
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = {"url_scheme": url.split(":", 1)[0], "fixture_bytes": len(pcm),
           "start_options": start_options or {}, "summary": summary,
           "overlap_pairs": pairs, "events": tr.events,
           "send_times_ms": [round(x, 1) for x in tr.send_times],
           "recv_times_ms": [round(x, 1) for x in tr.recv_times],
           "recv_rms": [round(x, 1) for x in tr.recv_rms],
           "sent_rms": [round(x, 1) for x in tr.sent_rms], "end": end}
    (out_dir / "trace.json").write_text(json.dumps(doc, indent=1))
    with wave.open(str(out_dir / "reply.wav"), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(hc.SAMPLE_RATE)
        w.writeframes(bytes(audio))
    return {"summary": summary, "end": end, "overlap_pairs": pairs}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("fixture")
    ap.add_argument("out_dir")
    ap.add_argument("--url", default=os.environ.get("REACHY_HARU_URL", ""))
    ap.add_argument("--ca-file", default=os.environ.get(hc.CA_FILE_ENV) or None)
    ap.add_argument("--trailing-silence", type=float, default=0.0)
    ap.add_argument("--card", action="store_true", help="send Reachy's Haru card + steering")
    a = ap.parse_args(argv)
    if not a.url:
        ap.error("--url or REACHY_HARU_URL is required")
    opts = None
    if a.card:
        from . import haru_config
        opts = {k: v for k, v in haru_config.start_message().items() if k not in ("type", "sample_rate")}
    res = asyncio.run(replay(a.url, Path(a.fixture), Path(a.out_dir), ca_file=a.ca_file,
                             start_options=opts, trailing_silence_s=a.trailing_silence))
    print(json.dumps({k: v for k, v in res["summary"].items() if k != "texts"}, indent=1))
    first = res["overlap_pairs"][:3]
    print("overlap (first 3):", json.dumps(first))
    print("texts:", json.dumps(res["summary"]["texts"][:12], ensure_ascii=False))
    return 0 if res["overlap_pairs"] else 1


if __name__ == "__main__":
    sys.exit(main())
