"""Guardian look-at verb — Guard-engaged queue must stay an accepted pending."""

from __future__ import annotations

from types import SimpleNamespace

from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
from reachy_subconscious_expression_app.subconscious.state_machine import State


class _Clear:
    def is_set(self) -> bool:
        return False


def test_look_at_while_guard_engaged_is_accepted_pending(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_LOOK_AT_REQUEST_FILE", str(tmp_path / "look-req.json"))
    monkeypatch.setenv("REACHY_LOOK_AT_RESULT_FILE", str(tmp_path / "look-res.json"))
    host = SimpleNamespace(
        _motor_estop=_Clear(),
        state=SimpleNamespace(current=State.IDLE),
        _reachy=object(),
        _guard_mode_active=True,
    )
    Guardian._handle_look_at_verb(host, "robot tank")
    got = lc.read_look_at_result()
    assert got is not None
    assert got["ok"] is True
    assert got["accepted"] is True
    assert got["status"] == "pending"
    assert got["reason"] == "queued_for_patrol"
    assert got["query"] == "robot tank"
    assert lc.consume_look_at_request() == "robot tank"


def test_look_at_while_sleeping_is_not_ok(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_LOOK_AT_REQUEST_FILE", str(tmp_path / "look-req.json"))
    monkeypatch.setenv("REACHY_LOOK_AT_RESULT_FILE", str(tmp_path / "look-res.json"))
    host = SimpleNamespace(
        _motor_estop=_Clear(),
        state=SimpleNamespace(current=State.SLEEPING),
        _reachy=object(),
        _guard_mode_active=False,
    )
    Guardian._handle_look_at_verb(host, "person")
    got = lc.read_look_at_result()
    assert got["ok"] is False
    assert got["reason"] == "sleeping"
    assert lc.consume_look_at_request() is None
