"""#424 — wakeword STOP_WORD_NAME is 'stop'."""

from __future__ import annotations

from reachy_subconscious_expression_app.wakewords import registry


def test_stop_word_name():
    assert registry.STOP_WORD_NAME == "stop"