"""pending_runs flock + age prune (debt D1/D2)."""

from __future__ import annotations

import time

import pytest

from reachy_subconscious_expression_app.agents import pending_runs as pr


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(pr, "_DEFAULT_PATH", tmp_path / "pending_agent_runs.json")
    monkeypatch.delenv("REACHY_PENDING_AGENT_RUNS_MAX_AGE_S", raising=False)


def test_append_remove_roundtrip():
    pr.append("run-a", "do a thing")
    pr.append("run-b", "do another")
    ids = {r["run_id"] for r in pr.read_all()}
    assert ids == {"run-a", "run-b"}
    pr.remove("run-a")
    ids = {r["run_id"] for r in pr.read_all()}
    assert ids == {"run-b"}


def test_prune_stale_on_read(monkeypatch):
    monkeypatch.setenv("REACHY_PENDING_AGENT_RUNS_MAX_AGE_S", "60")
    pr.append("fresh", "ok")
    # Inject a stale row under the lock via private write
    p = pr._path()
    with pr._locked(p):
        runs = pr._read_unlocked(p)
        runs.append({
            "run_id": "stale",
            "task_summary": "old",
            "submitted_at": time.time() - 3600,
        })
        pr._write_unlocked(p, runs)
    kept = pr.read_all()
    assert {r["run_id"] for r in kept} == {"fresh"}


def test_prune_disabled(monkeypatch):
    monkeypatch.setenv("REACHY_PENDING_AGENT_RUNS_MAX_AGE_S", "0")
    p = pr._path()
    with pr._locked(p):
        pr._write_unlocked(p, [{
            "run_id": "ancient",
            "task_summary": "x",
            "submitted_at": time.time() - 999999,
        }])
    assert len(pr.read_all()) == 1
