"""Gap coverage for expression_llm: the legacy hf_llm backend (never driven
by the suite), the unrecognised EXPRESS_LLM_MODE warning path, and
load_history/load_express_prompt edge shapes.
"""

from __future__ import annotations

import sys
import types
from unittest.mock import MagicMock

import pytest

from reachy_subconscious_expression_app.subconscious import expression_llm as xl


# ---- hf_llm (legacy EXPRESS_LLM_MODE=hf backend) ----------------------------


@pytest.fixture
def fake_hub(monkeypatch):
    """Install a fake huggingface_hub with a recording InferenceClient."""
    calls = {}

    class _FakeClient:
        def __init__(self, model=None, token=None, timeout=None):
            calls["model"] = model
            calls["token"] = token
            calls["timeout"] = timeout

        def chat_completion(self, messages=None, max_tokens=None, temperature=None):
            calls["messages"] = messages
            return calls["response"]

    mod = types.ModuleType("huggingface_hub")
    mod.InferenceClient = _FakeClient
    monkeypatch.setitem(sys.modules, "huggingface_hub", mod)
    monkeypatch.delenv("EXPRESS_HF_MODEL", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    return calls


def _ok_response(payload: str):
    rsp = MagicMock()
    rsp.choices = [MagicMock(message=MagicMock(content=payload))]
    return rsp


def test_hf_llm_builds_system_plus_history_messages(fake_hub):
    fake_hub["response"] = _ok_response("not json")
    history = [{"role": "user", "content": "hello"},
               {"role": "assistant", "content": "hi"}]
    xl.hf_llm(history, "EXPRESS PROMPT")
    msgs = fake_hub["messages"]
    assert msgs[0] == {"role": "system", "content": "EXPRESS PROMPT"}
    assert msgs[1:] == [{"role": "user", "content": "hello"},
                        {"role": "assistant", "content": "hi"}]


def test_hf_llm_truncates_history_to_last_10_and_caps_content(fake_hub):
    fake_hub["response"] = _ok_response("x")
    history = [{"role": "user", "content": f"m{i}" * 1} for i in range(25)]
    history.append({"role": "user", "content": "Z" * 2000})
    xl.hf_llm(history, "p")
    msgs = fake_hub["messages"]
    assert len(msgs) == 11  # system + last 10
    assert msgs[-1]["content"] == "Z" * 500  # capped


def test_hf_llm_skips_empty_history_entries(fake_hub):
    fake_hub["response"] = _ok_response("x")
    history = [{"role": "user", "content": ""},
               {"role": "", "content": "orphan"},
               {"role": "user", "content": "kept"}]
    xl.hf_llm(history, "p")
    assert [m["content"] for m in fake_hub["messages"][1:]] == ["kept"]


def test_hf_llm_model_resolution_env_beats_default(fake_hub, monkeypatch):
    monkeypatch.setenv("EXPRESS_HF_MODEL", "my-org/tiny")
    fake_hub["response"] = _ok_response("x")
    xl.hf_llm([], "p")
    assert fake_hub["model"] == "my-org/tiny"


def test_hf_llm_default_model_matches_curated_source_of_truth(fake_hub):
    from reachy_subconscious_expression_app.llm import llm_models
    fake_hub["response"] = _ok_response("x")
    xl.hf_llm([], "p")
    assert fake_hub["model"] == llm_models.EXPRESSION_DEFAULT_MODEL_ID


def test_hf_llm_network_failure_returns_none(fake_hub):
    class _Boom(Exception):
        pass

    def explode(*a, **kw):
        raise _Boom("socket reset")
    fake_hub["response"] = None
    # make chat_completion raise
    import huggingface_hub
    huggingface_hub.InferenceClient.chat_completion = explode
    assert xl.hf_llm([], "p") is None


def test_hf_llm_bad_response_shape_returns_none(fake_hub):
    rsp = MagicMock()
    rsp.choices = []          # IndexError inside the shape-read
    fake_hub["response"] = rsp
    assert xl.hf_llm([], "p") is None


def test_hf_llm_valid_payload_parses_to_desire(fake_hub):
    fake_hub["response"] = _ok_response(
        '{"source": "ambient", "intent": "calm", "prosody": "calm"}')
    d = xl.hf_llm([], "p")
    assert d is not None
    assert d.intent == "calm"


def test_hf_llm_unimportable_hub_returns_none(monkeypatch):
    monkeypatch.setitem(sys.modules, "huggingface_hub", None)
    assert xl.hf_llm([], "p") is None


# ---- make_default_llm mode resolution -----------------------------------------


def test_make_default_llm_hf_mode(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "hf")
    assert xl.make_default_llm() is xl.hf_llm


def test_make_default_llm_explicit_noop(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "noop")
    assert xl.make_default_llm() is xl.noop_llm


def test_make_default_llm_typo_falls_back_to_noop_loudly(monkeypatch, caplog):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instuctor")  # the documented typo
    import logging
    with caplog.at_level(logging.WARNING, logger="expression-llm"):
        fn = xl.make_default_llm()
    assert fn is xl.noop_llm
    assert any("not recognised" in r.message for r in caplog.records)


def test_make_default_llm_mode_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "INSTRUCTOR")
    assert xl.make_default_llm() is xl.instructor_llm


# ---- load_history / load_express_prompt edges ----------------------------------


def test_load_history_missing_file_returns_empty(monkeypatch, tmp_path):
    monkeypatch.setattr(xl, "CHAT_HISTORY_FILE", tmp_path / "nope.jsonl")
    assert xl.load_history() == []


def test_load_history_skips_malformed_lines(monkeypatch, tmp_path):
    f = tmp_path / "hist.jsonl"
    f.write_text('{"role": "user", "content": "ok"}\n'
                 "NOT JSON\n"
                 '{"role": "assistant", "content": "fine"}\n')
    monkeypatch.setattr(xl, "CHAT_HISTORY_FILE", f)
    h = xl.load_history()
    assert [e["content"] for e in h] == ["ok", "fine"]


def test_load_history_honours_limit(monkeypatch, tmp_path):
    f = tmp_path / "hist.jsonl"
    f.write_text("\n".join(
        f'{{"role": "user", "content": "m{i}"}}' for i in range(50)) + "\n")
    monkeypatch.setattr(xl, "CHAT_HISTORY_FILE", f)
    h = xl.load_history(limit=5)
    assert len(h) == 5
    assert h[-1]["content"] == "m49"
