"""Live NeMo diarize — tag parse, resample/chunk, interim vs final."""

from __future__ import annotations

import inspect

from reachy_subconscious_expression_app.conversation import live_diarize as ld
from reachy_subconscious_expression_app.conversation import pipecat_codec


def test_parse_speaker_tag_examples():
    assert ld.parse_speaker_tag(
        "<speaker_1> I checked the numbers."
    ) == (1, "I checked the numbers.")
    assert ld.parse_speaker_tag("<speaker_12>  hi") == (12, "hi")
    assert ld.parse_speaker_tag("<speaker_1>") == (1, "")
    assert ld.parse_speaker_tag("no tag here") == (None, "no tag here")
    assert ld.parse_speaker_tag("  <speaker_2>   text") == (2, "text")
    assert ld.parse_speaker_tag("") == (None, "")
    assert ld.parse_speaker_tag("   ") == (None, "")


def test_parse_speaker_tag_only_and_whitespace():
    assert ld.parse_speaker_tag("<speaker_3>   ") == (3, "")
    assert ld.parse_speaker_tag("\t<speaker_4>\nhello") == (4, "hello")


def test_parse_speaker_tag_case_and_multidigit():
    assert ld.parse_speaker_tag("<SPEAKER_10> yes") == (10, "yes")
    speaker_id, text = ld.parse_speaker_tag("<speaker_99> ok")
    assert speaker_id == 99
    assert text == "ok"


def test_downmix_averages_stereo():
    # L=1000, R=3000 → mono 2000; two samples.
    stereo = (
        (1000).to_bytes(2, "little", signed=True)
        + (3000).to_bytes(2, "little", signed=True)
        + (0).to_bytes(2, "little", signed=True)
        + (200).to_bytes(2, "little", signed=True)
    )
    mono = ld.downmix_to_mono_s16le(stereo, 2)
    assert len(mono) == 4
    first = int.from_bytes(mono[:2], "little", signed=True)
    second = int.from_bytes(mono[2:], "little", signed=True)
    assert first == 2000
    assert second == 100


def test_downmix_mono_passthrough():
    raw = b"\x01\x00\x02\x00"
    assert ld.downmix_to_mono_s16le(raw, 1) == raw


def test_resample_16k_passthrough():
    pcm = b"\x10\x00" * 320
    assert ld.resample_pcm16_mono(pcm, 16000) == pcm


def test_resample_48k_to_16k_length():
    pcm = b"\x00\x10" * 480  # 10 ms at 48 kHz
    out = ld.resample_pcm16_mono(pcm, 48000, 16000)
    assert len(out) == 160 * 2  # 10 ms at 16 kHz


def test_chunker_640_byte_frames_and_leftover():
    chunker = ld.PcmChunker(ld.CHUNK_BYTES)
    one = b"\x01\x00" * 320
    assert len(one) == 640
    assert chunker.push(one) == [one]
    assert chunker.leftover() == b""
    partial = b"\x02\x00" * 100
    assert chunker.push(partial) == []
    assert len(chunker.leftover()) == 200
    rest = b"\x03\x00" * 220
    frames = chunker.push(rest)
    assert len(frames) == 1
    assert len(frames[0]) == 640
    assert chunker.leftover() == b""


def test_to_pcm16_mono_16k_stereo_48k():
    # 48 kHz stereo, 20 ms → 960 frames * 2 ch * 2 bytes
    frame = b"\x00\x10\x00\x10" * 960
    out = ld.to_pcm16_mono_16k(frame, sample_rate=48000, channels=2)
    assert len(out) == ld.CHUNK_BYTES
    frames = ld.PcmChunker().push(out)
    assert frames == [out]


def test_interim_revisions_are_not_final_turns():
    client = ld.LiveDiarizeClient()
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_1> hel", "final": False, "timestamp": "1"},
    })
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_1> hello", "final": False, "timestamp": "2"},
    })
    assert client.final_turns() == []
    assert client.latest_interim() is not None
    assert client.latest_interim().text == "hello"
    assert client.latest_final() is None

    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {
            "text": "<speaker_1> hello there",
            "final": True,
            "timestamp": "3",
        },
    })
    finals = client.final_turns()
    assert len(finals) == 1
    assert finals[0].speaker_id == 1
    assert finals[0].text == "hello there"
    assert finals[0].final is True
    assert finals[0].timestamp == "3"

    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_2> wait", "final": False, "timestamp": "4"},
    })
    assert len(client.final_turns()) == 1
    assert client.latest_final().speaker_id == 1


def test_label_user_turn_uses_latest_final_without_replacing_moss():
    client = ld.LiveDiarizeClient()
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_2> nemo wording", "final": True},
    })
    labeled, meta = client.label_user_turn("moss wording")
    assert labeled == "Speaker 2: moss wording"
    assert meta["used"] is True
    assert meta["speaker_id"] == 2
    assert meta["final"] is True
    assert meta["age_ms"] is not None


def test_label_user_turn_skips_stale_final():
    now = [100.0]
    client = ld.LiveDiarizeClient(now_fn=lambda: now[0])
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_1> old", "final": True},
    })
    now[0] = 100.0 + ld.FINAL_STALE_S + 0.1
    labeled, meta = client.label_user_turn("later moss")
    assert labeled == "later moss"
    assert meta["used"] is False
    assert meta["speaker_id"] == 1


def test_label_user_turn_no_final_keeps_moss():
    client = ld.LiveDiarizeClient()
    labeled, meta = client.label_user_turn("plain")
    assert labeled == "plain"
    assert meta["used"] is False


def test_codec_roundtrip_audio_and_message():
    pcm = b"\x00\x01" * 320
    raw = pipecat_codec.encode_audio_raw_frame(pcm, frame_id=7)
    decoded = pipecat_codec.decode_frame(raw)
    assert decoded["kind"] == "audio"
    assert decoded["audio"] == pcm
    assert decoded["sample_rate"] == 16000
    assert decoded["num_channels"] == 1
    assert decoded["id"] == 7

    env = ld.client_ready_message("abc")
    msg = pipecat_codec.encode_message_frame(env)
    back = pipecat_codec.decode_frame(msg)
    assert back["kind"] == "message"
    assert back["data"]["type"] == "client-ready"
    assert back["data"]["label"] == "rtvi-ai"
    assert back["data"]["data"]["version"] == "1.1.0"
    assert "about" in back["data"]["data"]


def test_no_lan_hosts_in_module_sources():
    for mod in (ld, pipecat_codec):
        src = inspect.getsource(mod)
        assert "10.0." not in src
        assert "192.168." not in src
        assert "/home/" not in src
    assert "<diarize-host>" in inspect.getsource(ld)


def _reference_resample(pcm, src, dst):
    import array
    samples = array.array("h")
    samples.frombytes(pcm)
    n_out = max(1, int(round(len(samples) * dst / src)))
    if n_out == 1:
        return samples[:1].tobytes()
    last = len(samples) - 1
    out = array.array("h")
    scale = last / (n_out - 1)
    for i in range(n_out):
        pos = i * scale
        lo = int(pos)
        hi = min(lo + 1, last)
        frac = pos - lo
        val = samples[lo] * (1.0 - frac) + samples[hi] * frac
        out.append(int(round(max(-32768, min(32767, val)))))
    return out.tobytes()


def test_resample_is_vectorised_and_matches_the_reference_interpolation(monkeypatch):
    # The reply path resamples every 20 ms Pipecat frame on the conv loop; a
    # per-sample Python loop there starves WebRTC consent handling.
    import random
    rng = random.Random(7)
    for src, dst, n in ((48000, 16000, 960), (16000, 48000, 320),
                        (48000, 24000, 961), (44100, 16000, 441), (48000, 16000, 2)):
        pcm = b"".join(int(rng.randint(-32768, 32767)).to_bytes(2, "little", signed=True)
                       for _ in range(n))
        assert ld.resample_pcm16_mono(pcm, src, dst) == _reference_resample(pcm, src, dst)
    import array as _array
    monkeypatch.setattr(_array, "array", None)  # the hot path must not loop in Python
    assert len(ld.resample_pcm16_mono(b"\x00\x10" * 960, 48000, 16000)) == 640


def test_diarize_websocket_does_not_deflate_pcm(monkeypatch):
    import asyncio, sys, types
    seen = {}
    async def fake_connect(url, **kw):
        seen.update(kw)
        return object()

    mod = types.ModuleType("websockets.asyncio.client")
    mod.connect = fake_connect
    monkeypatch.setitem(sys.modules, "websockets.asyncio.client", mod)
    asyncio.run(ld._ws_connect("ws://example.invalid/ws"))
    assert seen.get("compression", "unset") is None
