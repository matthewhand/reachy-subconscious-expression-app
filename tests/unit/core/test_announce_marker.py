"""Announce activity marker — path override + read/write contract."""

from __future__ import annotations

import time
from pathlib import Path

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
    # hermetic: never touch the live default path
    assert p.exists()
    assert not str(p).startswith("/tmp/announce")


def test_empty_message_skipped(tmp_path, monkeypatch):
    p = tmp_path / "last.ts"
    monkeypatch.setenv(am.ENV_ANNOUNCE_MARKER, str(p))
    assert am.write_announce_marker("  ") is False
    assert am.read_announce_marker() is None


def test_missing_file_reads_none(tmp_path, monkeypatch):
    monkeypatch.setenv(am.ENV_ANNOUNCE_MARKER, str(tmp_path / "nope.ts"))
    assert am.read_announce_marker() is None


def test_suite_autouse_isolates_from_live_default(tmp_path):
    """Root conftest redirects REACHY_ANNOUNCE_MARKER_FILE per-test.

    Without an explicit monkeypatch here, write/read must still stay off
    the live ``/tmp/announce/last.ts`` contract (hermetic suite default).
    """
    p = am.announce_marker_path()
    assert p != am.DEFAULT_ANNOUNCE_MARKER
    assert p != Path("/tmp/announce/last.ts")
    assert am.write_announce_marker("suite isolation") is True
    row = am.read_announce_marker()
    assert row is not None
    assert row["message"] == "suite isolation"
    assert p.exists()
