"""#330 — Integrations naming collision: the settings accordion is disambiguated.

"Integrations" was an accordion (MCP-in-conversation), a settings page, and a
nav group. The accordion section is renamed "MCP in conversation" so operators
can tell it apart from the /integrations page and the nav group.
"""

from __future__ import annotations

from reachy_subconscious_expression_app.webui import settings_registry as reg


def test_integrations_section_renamed():
    sections = {s.id: s.label for s in reg.SECTIONS}
    assert sections["integrations"] == "MCP in conversation"
    assert sections["integrations"] != "Integrations"