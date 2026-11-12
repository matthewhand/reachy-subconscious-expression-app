"""Sleep (quiet) LLM tool — rename with quiet_hours alias."""

from __future__ import annotations

from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst


def test_sleep_quiet_tool_is_primary_with_quiet_hours_alias():
    names = tuple(t.name for t in cst.build_tools())
    assert "sleep_quiet" in names
    assert "quiet_hours" in names
    primary = next(t for t in cst.build_tools() if t.name == "sleep_quiet")
    alias = next(t for t in cst.build_tools() if t.name == "quiet_hours")
    desc = primary.description.lower()
    assert "sleep (quiet)" in desc
    assert "aloud" in primary.description
    assert alias.name == "quiet_hours"
