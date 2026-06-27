"""Notification-expression toggle — default ON, persistent.

The persistent flag is redirected to ``tmp_path`` so nothing touches the real
state dir.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.notifications import notify_expression


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(notify_expression, "NOTIFY_EXPRESSION_FILE",
                        tmp_path / "notify-expression.json")


def test_default_is_on():
    assert notify_expression.enabled() is True


def test_set_disabled_roundtrip_and_persists():
    assert notify_expression.set_enabled(False) is True
    assert notify_expression.enabled() is False
    assert json.loads(notify_expression.NOTIFY_EXPRESSION_FILE.read_text()) == {
        "enabled": False}
    assert notify_expression.set_enabled(True) is True
    assert notify_expression.enabled() is True


def test_corrupt_file_falls_back_to_on():
    notify_expression.NOTIFY_EXPRESSION_FILE.write_text("{not json")
    assert notify_expression.enabled() is True
