"""Issue #61 — the expression model backs off during barge-in storms, drops
results for cancelled turns, and retries at most once."""
from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.core import barge_signal
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.core.schema import MotionDesire
from reachy_subconscious_expression_app.subconscious import expression_llm as ex_mod
from reachy_subconscious_expression_app.subconscious.expression_llm import ExpressionLLM
from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine


@pytest.fixture(autouse=True)
def _reset():
    barge_signal.reset_for_tests()
    yield
    barge_signal.reset_for_tests()


def _ex(tmp_path, llm):
    q = DesiresQueue(path=tmp_path / "d.jsonl")
    return ExpressionLLM(state=StateMachine(initial=State.IDLE), queue=q, llm=llm,
                         t_quiet_s=0, t_throttle_s=0, engaged_fn=lambda: True), q


def _desire(*_a):
    return MotionDesire(source="ambient", intent="amused", intensity=0.5)


def test_storm_detection_window(monkeypatch):
    monkeypatch.setenv("REACHY_EXPRESS_STORM_COUNT", "3")
    monkeypatch.setenv("REACHY_EXPRESS_STORM_WINDOW_S", "20")
    for t in (100.0, 105.0):
        barge_signal.note_barge_event("rejected", now=t)
    assert not barge_signal.storm_active(now=106.0)
    barge_signal.note_barge_event("interrupt", now=106.0)
    assert barge_signal.storm_active(now=107.0)
    assert not barge_signal.storm_active(now=140.0)


def test_step_skips_call_during_storm(tmp_path):
    calls = []
    ex, q = _ex(tmp_path, lambda h, p: calls.append(1) or _desire())
    for _ in range(3):
        barge_signal.note_barge_event("rejected")
    assert ex.step() is None
    assert calls == [] and q.drain() == []


def test_result_discarded_when_turn_cancelled_mid_call(tmp_path):
    def llm(history, prompt):
        barge_signal.note_turn_cancelled()      # barge-in lands while in flight
        return _desire()

    ex, q = _ex(tmp_path, llm)
    assert ex.step() is None
    assert q.drain() == []


def test_result_kept_without_cancel(tmp_path):
    ex, q = _ex(tmp_path, lambda h, p: _desire())
    assert ex.step() is not None
    assert len(q.drain()) == 1


@pytest.mark.parametrize("env,want", [(None, 1), ("0", 0), ("1", 1), ("5", 1), ("x", 1)])
def test_express_max_retries_capped_at_one(monkeypatch, env, want):
    if env is None:
        monkeypatch.delenv("EXPRESS_LLM_MAX_RETRIES", raising=False)
    else:
        monkeypatch.setenv("EXPRESS_LLM_MAX_RETRIES", env)
    assert ex_mod.express_max_retries() == want


def test_instructor_call_uses_single_attempt_and_one_transport_retry(monkeypatch):
    seen = {}

    class _Client:
        class chat:
            class completions:
                @staticmethod
                def create(**kw):
                    seen["create"] = kw
                    return _desire()

    def fake_client(**kw):
        seen["client"] = kw
        return _Client(), "m"

    monkeypatch.setattr("reachy_subconscious_expression_app.llm.llm_models.analysis_client",
                        fake_client)
    assert ex_mod._call_instructor_hf(messages=[{"role": "user", "content": "hi"}]) is not None
    assert seen["client"]["max_retries"] == 1
    assert seen["create"]["max_retries"] == 1


def test_analysis_client_passes_transport_retries(monkeypatch):
    from reachy_subconscious_expression_app.llm import llm_models
    got = {}

    class FakeOpenAI:
        def __init__(self, **kw):
            got.update(kw)

    inst = types.ModuleType("instructor")
    inst.Mode = types.SimpleNamespace(MD_JSON="md", TOOLS="tools")
    inst.from_openai = lambda client, mode: "client"
    oa = types.ModuleType("openai")
    oa.OpenAI = FakeOpenAI
    monkeypatch.setitem(sys.modules, "instructor", inst)
    monkeypatch.setitem(sys.modules, "openai", oa)
    monkeypatch.setattr(llm_models, "analysis_endpoint", lambda: {
        "base_url": "http://llm.invalid/v1", "api_key": "k", "model": "m", "mode": "md_json"})
    llm_models.analysis_client(timeout_s=8.0, max_retries=1)
    assert got["max_retries"] == 1 and got["timeout"] == 8.0
    got.clear()
    llm_models.analysis_client(timeout_s=8.0)
    assert "max_retries" not in got
