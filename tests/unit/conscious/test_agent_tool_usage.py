"""D3 / issue #45 — agent tool-choice usage counters.

Each of the four Hermes delegation tools must increment a real key in
``agent-tool-usage.json``. The core/secondary tools used to import a
module that does not exist and swallow the error, so D3 never saw them.
"""

from __future__ import annotations

import asyncio

import pytest

from reachy_subconscious_expression_app.conscious import agent_tool_usage as u
from reachy_subconscious_expression_app.conscious.conv_agent_tool import (
    DelegateToAgentTool,
    DelegateToCoreHermesTool,
    DelegateToSecondaryHermesTool,
    SubmitAgentTaskTool,
)


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setattr(u, "USAGE_FILE", tmp_path / "agent-tool-usage.json")


async def _ok(task):
    return {"status": "done", "output": f"did:{task}"}


def test_record_blocking_and_async():
    u.record("blocking")
    u.record("blocking")
    u.record("async")
    snap = u.snapshot()
    assert snap["blocking"] == 2
    assert snap["async"] == 1
    assert snap["updated_at"] is not None


def test_record_accepts_sync_core_and_sync_secondary():
    u.record("sync_core")
    u.record("sync_core")
    u.record("sync_secondary")
    snap = u.snapshot()
    assert snap["sync_core"] == 2
    assert snap["sync_secondary"] == 1
    assert snap["blocking"] == 0
    assert snap["async"] == 0


def test_record_aliases_sync_to_blocking():
    """Generic delegate used to call record('sync'); keep that as blocking."""
    u.record("sync")
    assert u.snapshot()["blocking"] == 1


def test_snapshot_exposes_all_four_counters_when_empty():
    snap = u.snapshot()
    assert snap["blocking"] == 0
    assert snap["async"] == 0
    assert snap["sync_core"] == 0
    assert snap["sync_secondary"] == 0


def test_record_temp_name_is_unique(monkeypatch):
    import os

    seen = []
    real_replace = os.replace

    def spy_replace(src, dst):
        seen.append(str(src))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    u.record("blocking")
    u.record("async")
    assert len(seen) == 2
    assert seen[0] != seen[1]
    assert all(str(os.getpid()) in name for name in seen)


def test_record_rejects_unknown_key():
    with pytest.raises(ValueError, match="nope"):
        u.record("nope")
    assert u.snapshot()["blocking"] == 0


def test_delegate_to_agent_increments_blocking():
    asyncio.run(DelegateToAgentTool(runner=_ok)(None, task="plan"))
    assert u.snapshot()["blocking"] == 1
    assert u.snapshot()["async"] == 0


def test_delegate_to_core_increments_sync_core():
    asyncio.run(DelegateToCoreHermesTool(runner=_ok)(None, task="lookup"))
    snap = u.snapshot()
    assert snap["sync_core"] == 1
    assert snap["blocking"] == 0
    assert snap["sync_secondary"] == 0


def test_delegate_to_secondary_increments_sync_secondary():
    asyncio.run(DelegateToSecondaryHermesTool(runner=_ok)(None, task="second opinion"))
    snap = u.snapshot()
    assert snap["sync_secondary"] == 1
    assert snap["sync_core"] == 0


def test_submit_agent_task_increments_async():
    asyncio.run(SubmitAgentTaskTool(runner=_ok)(None, task="later"))
    snap = u.snapshot()
    assert snap["async"] == 1
    assert snap["blocking"] == 0


def test_submit_empty_task_does_not_count():
    out = asyncio.run(SubmitAgentTaskTool(runner=_ok)(None, task="  "))
    assert out["status"] == "error"
    assert u.snapshot()["async"] == 0


def test_no_conscious_bridge_import_in_conv_agent_tool():
    import inspect
    from pathlib import Path

    path = Path(inspect.getfile(DelegateToAgentTool))
    assert "conscious_bridge" not in path.read_text(encoding="utf-8")
