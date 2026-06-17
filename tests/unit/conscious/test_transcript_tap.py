"""Contract tests for M78 — conversation transcript tap.

The tap is a logging.Handler that mirrors finalized conv transcript turns
(logged as ``role=%s content=%s`` on the conv console logger) into the chat
history file the ExpressionLLM reads. We drive it by emitting real LogRecords
through Python's logging machinery so the tests exercise the same path the conv
loop does, not an internal shortcut.
"""

from __future__ import annotations

import json
import logging

import pytest

from reachy_subconscious_expression_app.conscious import transcript_tap as tt


def _log_transcript(role: str, content: str) -> None:
    """Emit a transcript line exactly as conv's Console.play_loop does."""
    logging.getLogger(tt.CONV_CONSOLE_LOGGER).info(
        tt._TRANSCRIPT_MSG, role, content
    )


def _read_lines(path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(ln) for ln in path.read_text().splitlines() if ln.strip()]


@pytest.fixture
def hist(tmp_path):
    return tmp_path / "chat.jsonl"


def test_captures_user_and_assistant_turns(hist):
    tap = tt.install_transcript_tap(hist)
    try:
        _log_transcript("user", "hello robot")
        _log_transcript("assistant", "hello human")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [(r["role"], r["content"]) for r in rows] == [
        ("user", "hello robot"),
        ("assistant", "hello human"),
    ]
    assert all("ts" in r for r in rows)
    assert tap.written == 2


def test_skips_partials_and_other_roles(hist):
    tap = tt.install_transcript_tap(hist)
    try:
        _log_transcript("user_partial", "hel")
        _log_transcript("tool", "play_emotion")
        _log_transcript("system", "boot")
        _log_transcript("user", "keep me")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [(r["role"], r["content"]) for r in rows] == [("user", "keep me")]


def test_skips_empty_and_error_content(hist):
    tap = tt.install_transcript_tap(hist)
    try:
        _log_transcript("assistant", "   ")
        _log_transcript("assistant", "[error] something broke")
        _log_transcript("assistant", "real reply")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [r["content"] for r in rows] == ["real reply"]


def test_ignores_unrelated_log_messages(hist):
    tap = tt.install_transcript_tap(hist)
    try:
        # Same logger, different (non-transcript) message format — must be ignored.
        logging.getLogger(tt.CONV_CONSOLE_LOGGER).info("connected to %s", "openai")
        # A different logger using the transcript format — must be ignored too.
        logging.getLogger("some.other.logger").info(
            tt._TRANSCRIPT_MSG, "user", "should not capture"
        )
        _log_transcript("user", "real")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [r["content"] for r in rows] == ["real"]


def test_install_clears_stale_transcript(hist):
    hist.write_text(json.dumps({"role": "user", "content": "stale"}) + "\n")
    tap = tt.install_transcript_tap(hist)  # clear=True default
    try:
        assert _read_lines(hist) == []  # cleared on install
        _log_transcript("user", "fresh")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [r["content"] for r in rows] == ["fresh"]


def test_install_no_clear_preserves(hist):
    hist.write_text(json.dumps({"role": "user", "content": "kept"}) + "\n")
    tap = tt.install_transcript_tap(hist, clear=False)
    try:
        _log_transcript("user", "added")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    assert [r["content"] for r in rows] == ["kept", "added"]


def test_remove_is_safe_with_none():
    # Must not raise.
    tt.remove_transcript_tap(None)


def test_emit_never_raises_on_bad_record(hist):
    """A malformed record (wrong args shape, non-str content) must be silently
    skipped — emit() swallows everything so it can't disturb the conv loop."""
    tap = tt.TranscriptTap(hist)

    def _rec(args):
        return logging.LogRecord(
            name=tt.CONV_CONSOLE_LOGGER, level=logging.INFO, pathname=__file__,
            lineno=1, msg=tt._TRANSCRIPT_MSG, args=args, exc_info=None,
        )

    # Wrong arity, non-str content, None args — none of these should raise.
    tap.emit(_rec(("user",)))          # 1-tuple, not (role, content)
    tap.emit(_rec(("user", 12345)))    # content not a str
    tap.emit(_rec(None))               # no args at all
    # A valid record still gets written afterwards.
    tap.emit(_rec(("user", "ok")))
    rows = _read_lines(hist)
    assert [r["content"] for r in rows] == ["ok"]


def test_trim_keeps_file_bounded(hist, monkeypatch):
    """Once the file grows past ~1.5x _MAX_LINES, it front-trims to _MAX_LINES."""
    monkeypatch.setattr(tt, "_MAX_LINES", 10)
    tap = tt.install_transcript_tap(hist)
    try:
        for i in range(200):
            _log_transcript("user", f"turn {i}")
    finally:
        tt.remove_transcript_tap(tap)
    rows = _read_lines(hist)
    # Trim is amortised (checked every 64 writes), so the file is bounded but
    # not exactly _MAX_LINES; assert it never blew far past the cap.
    assert len(rows) <= int(10 * 1.5) + 64
    # And the most recent turn is retained.
    assert rows[-1]["content"] == "turn 199"


def test_trim_is_atomic_no_tmp_leftover(hist, monkeypatch):
    """The trim replaces the file atomically (tmp + os.replace) so a concurrent
    cross-process reader (subconscious ExpressionLLM) never sees a truncated /
    empty file mid-rewrite. Verify no .tmp leftover and the file stays complete
    after many amortised trims."""
    monkeypatch.setattr(tt, "_MAX_LINES", 10)
    tap = tt.install_transcript_tap(hist)
    try:
        for i in range(200):
            _log_transcript("user", f"turn {i}")
    finally:
        tt.remove_transcript_tap(tap)
    assert not (hist.parent / (hist.name + ".tmp")).exists()   # cleaned up
    rows = _read_lines(hist)
    assert rows and rows[-1]["content"] == "turn 199"          # complete + valid
