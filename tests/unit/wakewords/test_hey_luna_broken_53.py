"""hey_luna must not be armable (issue #53)."""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.wakewords import armed_set


def test_hey_luna_in_broken_models():
    assert "hey_luna" in armed_set.BROKEN_MODELS


def test_set_armed_rejects_hey_luna():
    fake_avail = {"okay_nabu": object(), "hey_luna": object(), "hey_mycroft": object()}
    with pytest.raises(ValueError, match="hey_luna"):
        armed_set.set_armed(
            ["okay_nabu", "hey_luna"], default="okay_nabu", available=fake_avail,
        )


def test_armed_override_strips_hey_luna_from_persisted_file():
    """Legacy wake-armed.json listing hey_luna must not re-arm it."""
    path = armed_set.armed_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "armed": ["okay_nabu", "hey_luna"],
        "default": "okay_nabu",
    }))
    got = armed_set.armed_override()
    assert got is not None
    assert "hey_luna" not in got
    assert "okay_nabu" in got
