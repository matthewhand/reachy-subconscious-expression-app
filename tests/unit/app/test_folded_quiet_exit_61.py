"""Issue #61 — folded app exits via os._exit after atexit + flush, so daemon
threads cannot abort finalisation ("Fatal Python error: _enter_buffered_busy")."""
from __future__ import annotations

import pytest

import reachy_subconscious_expression_app.folded_app as folded_app


def test_quiet_exit_runs_atexit_then_os_exit(monkeypatch):
    seen = []
    monkeypatch.delenv("REACHY_QUIET_EXIT", raising=False)
    monkeypatch.setattr("atexit._run_exitfuncs", lambda: seen.append("atexit"))
    monkeypatch.setattr(folded_app.os, "_exit", lambda code: seen.append(("exit", code)))
    folded_app._exit_quietly(3)
    assert seen == ["atexit", ("exit", 3)]


def test_quiet_exit_can_be_disabled(monkeypatch):
    monkeypatch.setenv("REACHY_QUIET_EXIT", "0")
    with pytest.raises(SystemExit) as e:
        folded_app._exit_quietly(0)
    assert e.value.code == 0
