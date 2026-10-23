"""Issue #161 — 429/5xx backoff, circuit breaker, history, live-mic filter."""

from __future__ import annotations

import asyncio
import logging

import httpx
import pytest

from reachy_subconscious_expression_app.conversation import llm_circuit
from reachy_subconscious_expression_app.conversation.barge_policy import UtteranceStats
from reachy_subconscious_expression_app.conversation.transcript_hygiene import (
    is_noise_or_filler_transcript,
)
from tests.unit.conversation.test_cancel_stt_161 import (
    _FakeTTS,
    _GoodSSE,
    _StatusSSE,
    _capture_handler,
    _handler,
    _stub_modules,
    LP,
)


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(__import__("sys").modules, LP, raising=False)
    import importlib
    mod = importlib.import_module(LP)
    yield mod
    __import__("sys").modules.pop(LP, None)


@pytest.fixture(autouse=True)
def _reset_circuit():
    llm_circuit.get_circuit().reset()
    yield
    llm_circuit.get_circuit().reset()


def test_http_backoff_honours_retry_after_and_exp():
    assert llm_circuit.http_backoff_s(1, retry_after=1.5, jitter=0) == pytest.approx(1.5)
    assert llm_circuit.http_backoff_s(1, retry_after=30.0, jitter=0) == pytest.approx(4.0)
    assert llm_circuit.http_backoff_s(1, jitter=0) == pytest.approx(1.0)
    assert llm_circuit.http_backoff_s(2, jitter=0) == pytest.approx(2.0)
    assert llm_circuit.http_backoff_s(3, jitter=0) == pytest.approx(4.0)
    assert llm_circuit.http_backoff_s(4, jitter=0) == pytest.approx(4.0)
    with_j = llm_circuit.http_backoff_s(1, jitter=0.1)
    assert 1.0 <= with_j <= 1.2


def test_noise_shapes_never_reach_llm():
    for text in (
        "[sniff]",
        "[laughter] [cough]",
        "Okay.",
        "um",
        "嗯",
        "啊 哦",
        "ah um",
        "the the",
        "hello there",
    ):
        assert is_noise_or_filler_transcript(text) is True, text
    assert is_noise_or_filler_transcript("what time is it") is False
    assert is_noise_or_filler_transcript("Reachy look at me") is False


@pytest.mark.asyncio
async def test_5xx_uses_exp_backoff_not_connect_path(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    hits = {"n": 0}
    slept: list[float] = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            hits["n"] += 1
            if hits["n"] == 1:
                return _StatusSSE(503, b"unavailable")
            return _GoodSSE()

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    monkeypatch.setattr(lp, "http_backoff_s", lambda *a, **k: 1.0)
    await h._run_llm_and_tts("what time is it")
    assert hits["n"] == 2
    assert slept and slept[0] >= 1.0
    assert any("Hi there" in s for s in spoken)


@pytest.mark.asyncio
async def test_connect_error_does_not_use_http_backoff(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    slept: list[float] = []

    class _Boom:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            raise httpx.ConnectError("refused")

        async def aclose(self):
            self.is_closed = True

    monkeypatch.setattr(lp.httpx, "AsyncClient", lambda *a, **k: _Boom())
    h._http_client = _Boom()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        slept.append(float(delay))
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    await h._run_llm_and_tts("what time is it")
    assert not any(d >= 0.9 for d in slept)
    assert any("trouble thinking" in s.lower() for s in spoken)


@pytest.mark.asyncio
async def test_failed_turn_not_in_history(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    h.conversation_history.append({"role": "user", "content": "what time is it"})

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            return _StatusSSE(429, b"rate limited")

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    await h._run_llm_and_tts("what time is it")
    assert h.conversation_history == []
    assert not any(
        m.get("content") == "what time is it" for m in h.conversation_history
        if isinstance(m, dict)
    )


@pytest.mark.asyncio
async def test_successful_turn_stays_in_history(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    h.conversation_history.append({"role": "user", "content": "what time is it"})

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            return _GoodSSE()

    h._http_client = _Rec()
    await h._run_llm_and_tts("what time is it")
    roles = [m["role"] for m in h.conversation_history]
    assert "user" in roles
    assert "assistant" in roles


@pytest.mark.asyncio
async def test_breaker_opens_after_three_http_failures(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    hits = {"n": 0}

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            if "chat/completions" not in str(url):
                return _FakeTTS()
            hits["n"] += 1
            return _StatusSSE(429, b"rate limited", {"retry-after": "60"})

    h._http_client = _Rec()
    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **k):
        await real_sleep(0)

    monkeypatch.setattr(lp.asyncio, "sleep", spy_sleep)
    monkeypatch.setattr(llm_circuit, "in_quiet_or_night", lambda: False)
    for _ in range(3):
        h.conversation_history.append({"role": "user", "content": "what time is it"})
        await h._run_llm_and_tts("what time is it")
    first_hits = hits["n"]
    assert llm_circuit.get_circuit().is_open()
    await h._run_llm_and_tts("what time is it")
    await h._run_llm_and_tts("what time is it")
    assert hits["n"] == first_hits
    moment = [s for s in spoken if "moment" in s.lower()]
    assert len(moment) == 1


@pytest.mark.asyncio
async def test_breaker_skips_speak_at_night(lp, monkeypatch):
    h, spoken = _capture_handler(lp, monkeypatch, None)
    circ = llm_circuit.get_circuit()
    circ.consecutive_http = 3
    circ.note_http_failure(60)
    monkeypatch.setattr(llm_circuit, "in_quiet_or_night", lambda: True)
    await h._run_llm_and_tts("what time is it")
    assert not any("moment" in s.lower() for s in spoken)


@pytest.mark.asyncio
async def test_live_mic_filters_before_respond(lp):
    h = _handler(lp)
    seen: list[str] = []

    async def track(text, _wrapped=False):
        seen.append(text)

    h._respond_to_transcript = track

    async def fake_stt(wav, gen=None, is_current=None):
        return fake_stt.text

    h._transcribe_audio = fake_stt
    audio = b"\x00\x00" * 1600
    stats = UtteranceStats(duration_s=1.2, speech_frames=10, sq_sum=1e6)
    for text in ("[sniff]", "嗯", "ah um", "hello there"):
        fake_stt.text = text
        h._turn_gen = 0
        await h._process_turn(audio)
        h._cand_id = 1
        await h._process_candidate(audio, stats, cid=1)
        task = getattr(h, "_current_turn_task", None)
        if task is not None:
            await task
    assert seen == []
    fake_stt.text = "what time is it"
    h._turn_gen = 0
    await h._process_turn(audio)
    assert seen == ["what time is it"]


def test_expression_skips_when_breaker_open(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.subconscious.expression_llm import ExpressionLLM
    from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine

    called = {"n": 0}

    def boom(history, prompt):
        called["n"] += 1
        return None

    circ = llm_circuit.get_circuit()
    circ.consecutive_http = 3
    circ.note_http_failure(60)
    sm = StateMachine(initial=State.IDLE)
    sm.transition(State.LISTENING)
    sm.transition(State.THINKING)
    sm.transition(State.SPEAKING)
    ex = ExpressionLLM(
        state=sm, queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
        llm=boom, t_quiet_s=0, t_throttle_s=0,
    )
    assert ex.step() is None
    assert called["n"] == 0
