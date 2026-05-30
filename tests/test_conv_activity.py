"""M62 — conversation-activity heartbeat: the "is a chat live now?" signal."""

from __future__ import annotations

import time

import reachy_subconscious_expression_app.conscious.conv_activity as ca


def test_age_is_inf_when_never_stamped(tmp_path, monkeypatch):
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", tmp_path / "conv-activity.ts")
    assert ca.conversation_activity_age_s() == float("inf")


def test_mark_then_age_is_small(tmp_path, monkeypatch):
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", tmp_path / "conv-activity.ts")
    ca.mark_conversation_activity()
    age = ca.conversation_activity_age_s()
    assert 0.0 <= age < 2.0


def test_age_grows_with_a_stale_stamp(tmp_path, monkeypatch):
    f = tmp_path / "conv-activity.ts"
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", f)
    ca.mark_conversation_activity()
    # Backdate the stamp 60s into the past.
    old = time.time() - 60.0
    import os
    os.utime(f, (old, old))
    age = ca.conversation_activity_age_s()
    assert 58.0 < age < 62.0


def test_mark_never_raises_on_bad_path(tmp_path, monkeypatch):
    # A path whose parent does not exist -> write fails, but must be swallowed.
    monkeypatch.setattr(
        ca, "CONV_ACTIVITY_FILE", tmp_path / "missing" / "conv-activity.ts"
    )
    ca.mark_conversation_activity()  # no exception
    assert ca.conversation_activity_age_s() == float("inf")
