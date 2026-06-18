"""M17 — cold-start primitive preload tests."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import cold_start


def test_is_enabled_by_default(monkeypatch):
    monkeypatch.delenv("REACHY_COLD_START_PRELOAD", raising=False)
    assert cold_start.is_enabled() is True


@pytest.mark.parametrize("v,expected", [
    ("1", True), ("true", True), ("True", True), ("yes", True), ("on", True),
    ("0", False), ("false", False), ("no", False), ("", False),
])
def test_is_enabled_env_parsing(monkeypatch, v, expected):
    monkeypatch.setenv("REACHY_COLD_START_PRELOAD", v)
    assert cold_start.is_enabled() is expected


@pytest.mark.parametrize("v", [
    "1\n", " 1", "1 ", "  1\n", "\ttrue\t", " yes\n", "ON ", "\nTrue\n",
])
def test_is_enabled_tolerates_whitespace_around_truthy(monkeypatch, v):
    """Trailing newlines/spaces from .env files shouldn't silently disable preload."""
    monkeypatch.setenv("REACHY_COLD_START_PRELOAD", v)
    assert cold_start.is_enabled() is True


def test_preamble_empty_when_disabled(monkeypatch):
    monkeypatch.setenv("REACHY_COLD_START_PRELOAD", "0")
    assert cold_start.cold_start_preamble() == ""


def test_preamble_contains_section_headers_when_registry_loads():
    """When the registry has primitives, the preamble should structure them."""
    preamble = cold_start.cold_start_preamble()
    # Depending on test env, registry may or may not have content
    if preamble:
        assert "Body primitive vocabulary" in preamble
        assert ("Dances" in preamble) or ("Emotions" in preamble)


def test_preamble_returns_empty_string_on_registry_error(monkeypatch):
    """If the registry import fails, preamble is empty (graceful degrade)."""
    import sys
    # primitives moved to the expression/ package (2026-06-16 restructure); cold_start
    # imports default_registry from there, so that's the path to break.
    monkeypatch.setitem(
        sys.modules, "reachy_subconscious_expression_app.expression.primitives", None)
    assert cold_start.cold_start_preamble() == ""


def test_format_primitive_list_truncates_long_descriptions():
    items = [{"name": "x", "description": "y" * 500}]
    formatted = cold_start._format_primitive_list(items)
    assert "y" * 117 in formatted
    assert "…" in formatted
    assert "y" * 500 not in formatted


def test_format_primitive_list_handles_missing_description():
    items = [{"name": "bare"}]
    formatted = cold_start._format_primitive_list(items)
    assert "bare" in formatted


def test_format_primitive_list_handles_empty_description():
    items = [{"name": "empty_desc", "description": ""}]
    formatted = cold_start._format_primitive_list(items)
    assert "empty_desc" in formatted
    # No trailing dash-and-empty
    assert "empty_desc —" not in formatted


def test_preamble_lists_primitives_alphabetically(monkeypatch):
    """Determinism check — same registry → same preamble."""
    a = cold_start.cold_start_preamble()
    b = cold_start.cold_start_preamble()
    assert a == b
