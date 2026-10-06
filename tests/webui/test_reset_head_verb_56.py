"""Issue #56 (C1): POST /control/reset_head used to 500 (AttributeError on
the undefined ``VERB_RESET_HEAD``) after it had already written the zero
pose, and the guardian verb + neutral desire were never queued."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.core import live_contracts, motor_nudge
from reachy_subconscious_expression_app.core import queue as queue_mod


def test_reset_head_queues_guardian_verb_and_desire(tmp_path, monkeypatch):
    written = []
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: written.append(verb) or True)
    monkeypatch.setattr(motor_nudge, "write_pose", lambda pose: True)
    p = tmp_path / "desires.jsonl"
    real = queue_mod.DesiresQueue
    monkeypatch.setattr(queue_mod, "DesiresQueue", lambda: real(path=p))
    r = TestClient(server.app).post("/control/reset_head")
    assert r.status_code == 200, r.text
    assert written == [live_contracts.VERB_RESET_HEAD]
    assert p.read_text().strip()
