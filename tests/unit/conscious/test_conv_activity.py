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


class _CountingPath:
    """Stands in for the stamp file and counts writes."""

    def __init__(self, real):
        self.real, self.writes = real, 0

    def write_text(self, text):
        self.writes += 1
        return self.real.write_text(text)

    def stat(self):
        return self.real.stat()

    def unlink(self, missing_ok=False):
        return self.real.unlink(missing_ok=missing_ok)


def test_per_frame_marks_hit_the_disk_at_most_twice_a_second(tmp_path, monkeypatch):
    # The conv loop marks on every 20 ms speech/reply frame; a file write per
    # frame starves the loop that also answers WebRTC consent checks.
    f = _CountingPath(tmp_path / "conv-activity.ts")
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", f)
    clock = [1000.0]
    monkeypatch.setattr(ca.time, "monotonic", lambda: clock[0])
    for _ in range(25):                       # 0.5 s of 20 ms frames
        ca.mark_conversation_activity()
        clock[0] += 0.02
    assert f.writes == 1
    clock[0] = 1000.5
    ca.mark_conversation_activity()           # 0.5 s after the first stamp
    assert f.writes == 2
    assert ca.conversation_activity_age_s() < 2.0


def test_clear_then_mark_stamps_immediately(tmp_path, monkeypatch):
    f = _CountingPath(tmp_path / "conv-activity.ts")
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", f)
    monkeypatch.setattr(ca.time, "monotonic", lambda: 5.0)
    ca.mark_conversation_activity()
    ca.clear_conversation_activity()
    ca.mark_conversation_activity()
    assert f.writes == 2
    assert ca.conversation_activity_age_s() < 2.0
