"""Conversation transcript producer (M78).

The subconscious's ``ExpressionLLM`` (the transcript-driven ambient-motion
chooser) reads recent chat turns from ``REACHY_CHAT_HISTORY_FILE`` — but
nothing in our process, nor the stock conversation app, ever wrote that file,
so the chooser only ever saw an empty transcript. This module closes that gap.

The conv loop already surfaces every finalized turn: its ``Console.play_loop``
logs ``logger.info("role=%s content=%s", role, content)`` on the
``reachy_mini_conversation_app.console`` logger as it drains the realtime
handler's ``AdditionalOutputs``. We attach a tiny :class:`logging.Handler` to
that logger and read each record's ``args`` *structurally* — ``(role, content)``
— rather than scraping the formatted string, so a cosmetic log-format change
can't silently break the feed. Finalized ``user`` / ``assistant`` turns are
appended to the history file as JSON lines; partials (``user_partial``), tool
chatter and ``[error]`` markers are skipped.

Why tap the log rather than patch conv internals: it is the same loose-coupling
philosophy as ``ConvMovementBridge`` — we ride a stable public seam (the
transcript the conv app already emits) instead of reaching into its async
play-loop, so we don't rot against conv-app churn.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("conscious.transcript_tap")

# Must match subconscious.expression_llm.CHAT_HISTORY_FILE (same env + default)
# so the tap writes exactly where the chooser reads.
CHAT_HISTORY_FILE = Path(os.environ.get(
    "REACHY_CHAT_HISTORY_FILE", "/tmp/reachy-chat-history.jsonl"
))

# The conv console logger we listen on, and the exact format string it uses for
# a transcript line — we match on it so we don't capture unrelated records.
CONV_CONSOLE_LOGGER = "reachy_mini_conversation_app.console"
_TRANSCRIPT_MSG = "role=%s content=%s"

# Roles that represent real conversation content worth feeding the chooser.
_KEEP_ROLES = ("user", "assistant")

# Soft cap so a long-running session can't grow the file without bound. Kept
# well above ExpressionLLM's tail window (50) so trimming never drops context
# the chooser would still read.
_MAX_LINES = int(os.environ.get("REACHY_CHAT_HISTORY_MAX_LINES", "400"))


class TranscriptTap(logging.Handler):
    """A logging handler that mirrors conv transcript turns into the history
    file. Best-effort and self-contained: every failure is swallowed so it can
    never disturb the conv loop it is observing."""

    def __init__(self, path: Path | None = None) -> None:
        super().__init__()
        self.path = path or CHAT_HISTORY_FILE
        self._lock = threading.Lock()
        self.written = 0  # diagnostics

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        try:
            role, content = self._extract(record)
            if role is None or not content:
                return
            self._append(role, content)
            self._record_mood(role, content)
        except Exception:
            # A logging handler must never raise into the emitting thread.
            pass

    def _record_mood(self, role: str, content: str) -> None:
        """M27 — a finalized *user* turn nudges the live mood (someone is
        talking to us), and its CONTENT is run through the offline rule
        sentiment classifier so praise / complaints move valence too
        (``mood_state.record_user_turn``). Best-effort bookkeeping, same
        contract as the rest of this handler: a mood failure must never
        disturb the conv loop."""
        if role != "user":
            return
        try:
            from ..expression.mood_state import record_user_turn
            record_user_turn(content)
        except Exception:
            log.debug("mood record_user_turn failed (non-fatal)",
                      exc_info=True)

    def _extract(self, record: logging.LogRecord) -> tuple[str | None, str]:
        """Pull ``(role, content)`` from a transcript record, or ``(None, "")``.

        Reads ``record.args`` structurally so we don't depend on the rendered
        string. Only finalized user/assistant turns pass the filter.
        """
        if record.name != CONV_CONSOLE_LOGGER:
            return None, ""
        if record.msg != _TRANSCRIPT_MSG:
            return None, ""
        args = record.args
        if not isinstance(args, tuple) or len(args) != 2:
            return None, ""
        role, content = args
        if role not in _KEEP_ROLES:
            return None, ""
        if not isinstance(content, str):
            return None, ""
        content = content.strip()
        if not content or content.startswith("[error]"):
            return None, ""
        return role, content

    def _append(self, role: str, content: str) -> None:
        rec = json.dumps({"role": role, "content": content, "ts": time.time()})
        with self._lock:
            with self.path.open("a", encoding="utf-8") as f:
                f.write(rec + "\n")
            self.written += 1
            self._maybe_trim()

    def _maybe_trim(self) -> None:
        """Keep the file from growing unbounded. Front-trims to the last
        ``_MAX_LINES`` lines once it grows past ~1.5× that, amortising the cost.
        Caller holds the lock."""
        try:
            if self.written % 64 != 0:  # only check occasionally
                return
            lines = self.path.read_text(encoding="utf-8").splitlines()
            if len(lines) <= int(_MAX_LINES * 1.5):
                return
            # Atomic replace so the cross-process reader (subconscious
            # ExpressionLLM, which read_text()s this file) never observes a
            # truncated/empty file mid-rewrite — that transient short read used
            # to look like a session-clear and spuriously rebaseline its word
            # cursor.
            trimmed = "\n".join(lines[-_MAX_LINES:]) + "\n"
            tmp = self.path.parent / (self.path.name + ".tmp")
            tmp.write_text(trimmed, encoding="utf-8")
            os.replace(tmp, self.path)
        except Exception:
            log.debug("transcript trim failed (non-fatal)", exc_info=True)


def install_transcript_tap(path: Path | None = None,
                           *, clear: bool = True) -> TranscriptTap:
    """Attach a :class:`TranscriptTap` to the conv console logger.

    ``clear`` truncates any stale transcript first so a new conversation
    session doesn't feed the chooser hours-old context. Returns the handler so
    the caller can :func:`remove_transcript_tap` it on teardown.
    """
    target = path or CHAT_HISTORY_FILE
    if clear:
        try:
            target.write_text("", encoding="utf-8")
        except Exception:
            log.debug("transcript clear failed (non-fatal)", exc_info=True)
    tap = TranscriptTap(target)
    tap.setLevel(logging.INFO)
    conv_logger = logging.getLogger(CONV_CONSOLE_LOGGER)
    # The conv console logger's effective level can sit above INFO (it inherits
    # root's WARNING unless conv has configured it), which would filter the
    # transcript records before our handler ever sees them. Floor it at INFO so
    # the tap reliably observes every turn regardless of conv's logging setup.
    if conv_logger.getEffectiveLevel() > logging.INFO:
        conv_logger.setLevel(logging.INFO)
    conv_logger.addHandler(tap)
    log.info("transcript tap installed -> %s", target)
    return tap


def remove_transcript_tap(tap: TranscriptTap | None) -> None:
    """Detach a previously-installed tap. Safe with ``None``."""
    if tap is None:
        return
    try:
        logging.getLogger(CONV_CONSOLE_LOGGER).removeHandler(tap)
        log.info("transcript tap removed (wrote %d turns)", tap.written)
    except Exception:
        log.debug("transcript tap removal failed (non-fatal)", exc_info=True)
