"""Speech said between the wake word and Pipecat going live is not lost.

Live (diag5c): wake 13:28:59.03, conversation mic reader 13:29:07.32,
Pipecat connected 13:29:08.24, so ~8.3 s of the user's words after the
wake word went nowhere. The wake-word listener keeps reading the same mic
the whole time; its frame tap now buffers from the wake (in memory) and
the Pipecat client sends that buffer first when its track goes live,
faster than real time so the conversation catches up.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace

import numpy as np
import pytest

from reachy_subconscious_expression_app.conversation import pipecat_client as pc
from reachy_subconscious_expression_app.conversation import wake_preroll as wp

CHUNK = 480  # listener block: 30 ms at 16 kHz


def _blk(value: int, n: int = CHUNK) -> bytes:
    return np.full(n, value, dtype=np.int16).tobytes()


class _Clock:
    def __init__(self) -> None:
        self.t = 100.0

    def __call__(self) -> float:
        return self.t


@pytest.fixture(autouse=True)
def _reset():
    wp.reset_for_tests()
    yield
    wp.reset_for_tests()


def _listener():
    return SimpleNamespace(frame_tap=None)


# ---- buffer ---------------------------------------------------------------

def test_wake_taps_the_listener_mic_and_hands_audio_over_once(caplog):
    lst = _listener()
    clock = _Clock()
    with caplog.at_level(logging.INFO, logger=wp.log.name):
        assert wp.begin(lst, reason="wakeword", clock=clock) is True
        assert lst.frame_tap is not None
        clock.t += 0.03
        for v in (1, 2, 3):
            lst.frame_tap(_blk(v))
    assert "first mic frame 30 ms after wake" in caplog.text
    pcm = np.frombuffer(wp.take(), dtype=np.int16)
    assert pcm.size == 3 * CHUNK
    assert list(pcm[::CHUNK]) == [1, 2, 3], "oldest first, nothing missing"
    assert lst.frame_tap is None, "tap removed once handed over"
    assert wp.take() == b"", "handed over once only"


def test_frames_after_take_are_ignored():
    lst = _listener()
    wp.begin(lst)
    tap = lst.frame_tap
    wp.take()
    tap(_blk(9))  # listener thread raced the detach
    assert wp.take() == b""


def test_buffer_is_bounded_newest_kept(caplog):
    buf = wp.WakePreroll(max_s=0.09)  # 3 blocks
    with caplog.at_level(logging.WARNING, logger=wp.log.name):
        for v in range(1, 6):
            buf.push(_blk(v))
    pcm = np.frombuffer(buf.take(), dtype=np.int16)
    assert list(pcm[::CHUNK]) == [3, 4, 5]
    assert "dropping oldest" in caplog.text


def test_unused_buffer_expires_and_detaches(caplog):
    lst = _listener()
    clock = _Clock()
    wp.begin(lst, clock=clock)
    lst.frame_tap(_blk(1))
    clock.t += wp.WAKE_PREROLL_TTL_S + 1
    with caplog.at_level(logging.WARNING, logger=wp.log.name):
        lst.frame_tap(_blk(2))
    assert lst.frame_tap is None
    assert "expired unused" in caplog.text
    assert wp.take() == b""


def test_busy_tap_is_left_alone_and_logged(caplog):
    other = object()
    lst = SimpleNamespace(frame_tap=other)
    with caplog.at_level(logging.WARNING, logger=wp.log.name):
        assert wp.begin(lst, reason="wakeword") is False
    assert lst.frame_tap is other
    assert "tap busy" in caplog.text


def test_no_listener_is_logged_not_silent(caplog):
    with caplog.at_level(logging.WARNING, logger=wp.log.name):
        assert wp.begin(None, reason="simulate") is False
    assert "no wake-word mic" in caplog.text


def test_cancel_discards_and_detaches():
    lst = _listener()
    wp.begin(lst)
    lst.frame_tap(_blk(4))
    wp.cancel("hang-up")
    assert lst.frame_tap is None
    assert wp.take() == b""


def test_never_written_to_disk(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    lst = _listener()
    wp.begin(lst)
    for _ in range(10):
        lst.frame_tap(_blk(5))
    wp.take()
    assert list(tmp_path.iterdir()) == []


# ---- Pipecat client ---------------------------------------------------------

def _client() -> pc.PipecatClient:
    client = pc.PipecatClient()
    client._closed = False
    client._ready = False
    client._audio = asyncio.Queue(maxsize=50)
    client._wake_preroll_due = True  # set by ensure_running for a new chat
    return client


def _wake_with(blocks) -> None:
    lst = _listener()
    wp.begin(lst)
    for v in blocks:
        lst.frame_tap(_blk(v))


def test_first_ready_sends_the_wake_buffer_first(caplog):
    hum, speech = 300, 8000
    _wake_with([hum] * 40 + [speech] * 100)  # 1.2 s hum, then 3 s of speech
    client = _client()
    client.feed(np.full(320, 7, dtype=np.int16).tobytes())  # conv mic overlap
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        client._mark_ready()
    client.feed(np.full(320, 99, dtype=np.int16).tobytes())
    first = client._audio.get_nowait()
    assert isinstance(first, pc.MicPreroll)
    pcm = np.frombuffer(first, dtype=np.int16)
    assert int((pcm == speech).sum()) == 100 * CHUNK, "every word kept"
    assert int((pcm == hum).sum()) == int(pc.MIC_PREROLL_S * 16000), "300 ms lead-in"
    assert 7 not in pcm, "conv-mic pre-roll overlaps the wake buffer: dropped"
    live = np.frombuffer(client._audio.get_nowait(), dtype=np.int16)
    assert int(live[0]) == 99
    assert client._audio.empty()
    assert "wake pre-roll" in caplog.text


def test_reconnect_does_not_replay_a_wake_buffer():
    client = _client()
    _wake_with([8000] * 5)
    client._mark_ready()
    client._audio.get_nowait()
    client._ready = False  # drop + reconnect within the same chat
    _wake_with([1234] * 5)  # a buffer that must not be consumed here
    client.feed(np.full(320, 42, dtype=np.int16).tobytes())
    client._mark_ready()
    out = np.frombuffer(client._audio.get_nowait(), dtype=np.int16)
    assert int(out[0]) == 42 and 1234 not in out
    assert wp.take() != b"", "left for its own chat"


def test_without_wake_buffer_the_conv_preroll_still_goes():
    client = _client()
    client.feed(np.full(320, 11, dtype=np.int16).tobytes())
    client._mark_ready()
    out = np.frombuffer(client._audio.get_nowait(), dtype=np.int16)
    assert int(out[0]) == 11


def test_trim_keeps_speech_and_lead_in():
    pcm = np.concatenate([
        np.full(16000, 300, dtype=np.int16), np.full(8000, 8000, dtype=np.int16),
        np.full(4000, 300, dtype=np.int16), np.full(4000, 6000, dtype=np.int16),
    ]).tobytes()
    kept, skipped_ms = pc.trim_wake_preroll(pcm)
    k = np.frombuffer(kept, dtype=np.int16)
    guard = int(pc.MIC_PREROLL_S * 16000)
    assert k.size == guard + 8000 + 4000 + 4000, "only leading quiet dropped"
    assert skipped_ms == (16000 - guard) * 1000 // 16000


def test_trim_all_quiet_keeps_only_lead_in():
    kept, _ = pc.trim_wake_preroll(np.full(32000, 300, dtype=np.int16).tobytes())
    assert len(kept) // 2 == int(pc.MIC_PREROLL_S * 16000)


# ---- track catch-up ---------------------------------------------------------

@pytest.mark.asyncio
async def test_track_sends_wake_preroll_faster_than_real_time(caplog):
    q: asyncio.Queue[bytes] = asyncio.Queue(maxsize=50)
    track = pc._new_mic_track(q)
    await track.next_frame()
    speech = np.full(int(1.5 * 16000), 8000, dtype=np.int16).tobytes()
    q.put_nowait(pc.MicPreroll(speech))
    n = int(1.5 * pc.MIC_RATE) // pc.MIC_FRAME
    sent = []
    t0 = time.monotonic()
    with caplog.at_level(logging.INFO, logger=pc.logger.name):
        for _ in range(n):
            q.put_nowait(np.full(320, 5000, dtype=np.int16).tobytes())  # live mic
            sent.append((await track.next_frame()).to_ndarray().reshape(-1))
        while True:
            f = (await track.next_frame()).to_ndarray().reshape(-1)
            sent.append(f)
            if track._catchup is False:
                break
    took = time.monotonic() - t0
    out = np.concatenate(sent)
    assert int((out == 8000).sum()) == int(1.5 * pc.MIC_RATE), "no speech dropped"
    assert int((out == 5000).sum()) > 0
    assert "lag cap dropped" not in caplog.text
    assert took < 1.5 * 0.8, f"should finish faster than real time, took {took:.2f}s > {1.5 * 0.8:.2f}s"
    assert "caught up" in caplog.text
    t1 = time.monotonic()
    for _ in range(10):
        await track.next_frame()
    assert time.monotonic() - t1 >= 0.17, "back to real-time pacing"


# ---- guardian ---------------------------------------------------------------

def test_guardian_starts_buffer_on_chat_start_and_cancels_on_stop(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.conscious_hook import ConsciousHook
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine

    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "prev")
    seen = []

    class _Hook(ConsciousHook):
        active = False

        def start(self):
            seen.append(lst.frame_tap is not None)  # tap is live before the conv starts
            self.active = True

        def stop(self):
            self.active = False

        def is_active(self):
            return self.active

    lst = _listener()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"), conscious=_Hook())
    g._listener = lst
    g._start_conversation(reason="wakeword")
    assert seen == [True]
    g._stop_conversation(reason="hang-up")
    assert lst.frame_tap is None and wp.take() == b""


def test_guardian_does_not_buffer_when_chat_already_running(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.behaviours import listening
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.conscious_hook import ConsciousHook
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine

    monkeypatch.setattr(listening, "LISTENING_FILE", tmp_path / "listening")
    monkeypatch.setattr(listening, "PREV_FILE", tmp_path / "prev")

    class _Live(ConsciousHook):
        def start(self):
            pass

        def is_active(self):
            return True

    lst = _listener()
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"), conscious=_Live())
    g._listener = lst
    g._start_conversation(reason="wake-awake")
    assert lst.frame_tap is None


def test_concurrent_begins_leave_one_buffer_owning_the_tap():
    """Amazon Q (#200): two begin() calls racing must not orphan a buffer."""
    import threading
    import time as _t

    meet = threading.Barrier(2, timeout=0.3)

    class SlowListener:
        """Both begins read the tap together; the first setter is slow."""

        def __init__(self):
            self._tap = None
            self._sets = 0

        @property
        def frame_tap(self):
            try:
                meet.wait()
            except threading.BrokenBarrierError:
                pass
            return self._tap

        @frame_tap.setter
        def frame_tap(self, v):
            self._sets += 1
            if self._sets == 1 and v is not None:
                _t.sleep(0.1)
            self._tap = v

    wp.reset_for_tests()
    lst = SlowListener()
    results = []
    threads = [threading.Thread(target=lambda: results.append(wp.begin(lst, reason="race")))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    cur = wp._current
    assert cur is not None
    assert lst._tap == cur.push
    lst._tap(b"\x01\x00" * 160)
    assert wp.take() == b"\x01\x00" * 160
    assert lst._tap is None


def test_tiny_quiet_wake_buffer_still_goes_live():
    """Amazon Q (#200): a short, all-quiet buffer must not leave the client
    not-ready."""
    _wake_with([0] * 2)  # 60 ms of silence, shorter than the lead-in guard
    client = _client()
    client._mark_ready()
    assert client._ready is True
    first = client._audio.get_nowait()
    assert isinstance(first, pc.MicPreroll) and len(first) == 2 * CHUNK * 2
    client.feed(np.full(320, 99, dtype=np.int16).tobytes())
    assert int(np.frombuffer(client._audio.get_nowait(), dtype=np.int16)[0]) == 99


# --- #201: audio lost between wake and hand-over is measured and reported ---

class _Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def _block(ms=30):
    return b"\x00\x00" * (16 * ms)


def test_preroll_reports_mic_gaps_on_take(caplog):
    from reachy_subconscious_expression_app.conversation.wake_preroll import WakePreroll
    clk = _Clock()
    w = WakePreroll(clock=clk)
    for _ in range(10):          # 300 ms of steady 30 ms reads
        clk.t += 0.03
        w.push(_block())
    clk.t += 1.03                # reader stalled ~1 s; driver kept only 30 ms
    w.push(_block())
    for _ in range(5):
        clk.t += 0.03
        w.push(_block())
    caplog.set_level(logging.INFO)
    data = w.take()
    assert len(data) == 16 * 2 * 30 * 16
    assert w.lost_ms >= 900
    assert w.gaps and abs(w.gaps[0][0] - 1.33) < 0.05 and w.gaps[0][1] >= 900
    warn = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert warn and "lost" in warn[0].getMessage()


def test_preroll_steady_reads_report_no_loss(caplog):
    from reachy_subconscious_expression_app.conversation.wake_preroll import WakePreroll
    clk = _Clock()
    w = WakePreroll(clock=clk)
    for i in range(50):
        clk.t += 0.03 + (0.02 if i % 7 == 0 else 0.0) - (0.02 if i % 7 == 1 else 0.0)
        w.push(_block())
    caplog.set_level(logging.INFO)
    w.take()
    assert w.lost_ms < 100
    assert not w.gaps
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]
