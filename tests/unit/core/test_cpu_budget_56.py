"""Issue #56 (C8): CPU budget signal + chat-tracking throttle."""

from __future__ import annotations

import os

import pytest

from reachy_subconscious_expression_app.core import cpu_budget


@pytest.fixture(autouse=True)
def _reset():
    cpu_budget._reset_for_tests()
    yield
    cpu_budget._reset_for_tests()


def test_busy_during_and_shortly_after_heavy_work():
    assert cpu_budget.busy() is False
    with cpu_budget.heavy_inference("stt"):
        assert cpu_budget.busy(grace_s=0) is True
        with cpu_budget.heavy_inference("llm"):
            assert cpu_budget.active_kinds() == ["llm", "stt"]
    assert cpu_budget.active_kinds() == []
    assert cpu_budget.busy(grace_s=60) is True
    assert cpu_budget.busy(grace_s=0) is False


def test_torch_threads_default_and_cap(monkeypatch):
    monkeypatch.delenv(cpu_budget.TORCH_THREADS_ENV, raising=False)
    assert cpu_budget.torch_threads() == min(2, os.cpu_count() or 2)
    monkeypatch.setenv(cpu_budget.TORCH_THREADS_ENV, "1")
    assert cpu_budget.torch_threads() == 1
    monkeypatch.setenv(cpu_budget.TORCH_THREADS_ENV, "junk")
    assert cpu_budget.torch_threads() == min(2, os.cpu_count() or 2)


def test_cap_torch_threads_calls_set_num_threads(monkeypatch):
    import sys
    import types
    seen = []
    fake = types.SimpleNamespace(set_num_threads=lambda n: seen.append(n))
    monkeypatch.setitem(sys.modules, "torch", fake)
    monkeypatch.setenv(cpu_budget.TORCH_THREADS_ENV, "1")
    assert cpu_budget.cap_torch_threads() == 1
    assert cpu_budget.cap_torch_threads() == 1        # idempotent
    assert seen == [1]


def test_chat_tracking_interval_backs_off_while_busy():
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = Guardian.__new__(Guardian)
    assert g._chat_track_interval() == Guardian.CHAT_TRACK_INTERVAL_S
    with cpu_budget.heavy_inference("stt"):
        assert g._chat_track_interval() == Guardian.CHAT_TRACK_BUSY_INTERVAL_S
    assert Guardian.CHAT_TRACK_BUSY_INTERVAL_S >= 1.0
