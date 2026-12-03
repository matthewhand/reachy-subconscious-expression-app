"""#434 — SETTINGS_NAV groups are distinct."""

from __future__ import annotations

from reachy_subconscious_expression_app.webui import server


def test_nav_groups_distinct():
    labels = [g for g, _ in server.SETTINGS_NAV]
    assert len(labels) == len(set(labels)), labels
    # slugs unique across groups
    slugs = [s for _, items in server.SETTINGS_NAV for s, _ in items]
    assert len(slugs) == len(set(slugs)), slugs