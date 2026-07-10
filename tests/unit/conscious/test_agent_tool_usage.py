"""D3 — agent tool choice usage counters."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conscious import agent_tool_usage as u


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setattr(u, "USAGE_FILE", tmp_path / "agent-tool-usage.json")


def test_record_blocking_and_async():
    u.record("blocking")
    u.record("blocking")
    u.record("async")
    snap = u.snapshot()
    assert snap["blocking"] == 2
    assert snap["async"] == 1
    assert snap["updated_at"] is not None


def test_record_ignores_garbage():
    u.record("nope")
    assert u.snapshot()["blocking"] == 0
