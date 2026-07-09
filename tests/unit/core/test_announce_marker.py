"""Announce activity marker — path override + read/write contract."""

from __future__ import annotations

import time

from reachy_subconscious_expression_app.core import announce_marker as am


def test_write_read_roundtrip(tmp_path, monkeypatch):
    p = tmp_path / "last.ts"
    monkeypatch.setenv(am.ENV_ANNOUNCE_MARKER, str(p))
    assert am.announce_marker_path() == p
    assert am.write_announce_marker("hello from test") is True
    row = am.read_announce_marker()
    assert row is not None
    assert row["message"] == "hello from test"
    # timestamp is parseable epoch
    assert float(row["timestamp"]) <= time.time() + 1


def test_empty_message_skipped(tmp_path, monkeypatch):
    p = tmp_path / "last.ts"
    monkeypatch.setenv(am.ENV_ANNOUNCE_MARKER, str(p))
    assert am.write_announce_marker("  ") is False
    assert am.read_announce_marker() is None


def test_missing_file_reads_none(tmp_path, monkeypatch):
    monkeypatch.setenv(am.ENV_ANNOUNCE_MARKER, str(tmp_path / "nope.ts"))
    assert am.read_announce_marker() is None
