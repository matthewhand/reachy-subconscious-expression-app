"""Structural contract: the UI/UX behaviour report must stay present and cover
the gating sections the goal plan requires (nav inventory, sequencing, motor
mitigations, TTS mitigations) with source-traceable citations.

This drives the shipped artifact ``docs/UI_UX_BEHAVIOUR_REPORT.md`` — not a
re-implementation of product behaviour.
"""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[3]
REPORT = REPO / "docs" / "UI_UX_BEHAVIOUR_REPORT.md"
SERVER = REPO / "reachy_subconscious_expression_app" / "webui" / "server.py"
TEMPLATES = REPO / "reachy_subconscious_expression_app" / "webui" / "templates"


@pytest.fixture(scope="module")
def report_text() -> str:
    assert REPORT.is_file(), f"missing report at {REPORT}"
    text = REPORT.read_text(encoding="utf-8")
    assert len(text) > 2000, "report is suspiciously short"
    return text


def test_report_has_required_major_sections(report_text: str):
    # Plan gating: separate identifiable sections, not one dump.
    required = [
        "## 1. Operator UI/UX inventory",
        "## 2. Runtime behaviour and sequencing",
        "## 3. Motor-conflict mitigations",
        "## 4. TTS / audio conflict mitigations",
    ]
    for h in required:
        assert h in report_text, f"missing section heading: {h}"


def test_report_inventories_every_nav_tab(report_text: str):
    """Every major NAV / SETTINGS_NAV label from server.py appears in the report."""
    server = SERVER.read_text(encoding="utf-8")
    # Live group (Overview is global chrome; Guard/Motors/Diary/Puppet not tabs)
    for label in (
        "Operating Mode", "Signals",
    ):
        assert label in report_text, f"Live tab {label!r} missing from report"
    assert "Overview" in report_text  # documented as persistent chrome
    assert "Guard" in report_text
    for slug in (
        "glance", "signals",
    ):
        assert f'("{slug}"' in server, f"nav slug {slug!r} missing from server.py"
    assert '("glance", "Operating Mode")' in server
    nav_block = server.split("NAV_GROUPS")[1].split("SETTINGS_NAV")[0]
    assert '("diary"' not in nav_block
    assert '("motors"' not in nav_block
    assert '("guard"' not in nav_block
    assert '("overview"' not in nav_block
    # Settings-area pages (Voice labeled WIP in nav)
    for label in (
        "Personas", "Wake words", "Credentials", "Backends",
        "Prompts", "Tools", "Skills", "Agents", "MCP Bridges", "Integrations",
    ):
        assert label in report_text, f"Settings tab {label!r} missing from report"
    assert "Voice (WIP)" in report_text or "Voice" in report_text
    assert "Voice (WIP)" in server
    # Template files for each operational/settings slug exist
    for slug in (
        "glance", "signals", "diary",
        "settings", "personas", "wake_words", "credentials", "backends", "voice",
        "prompts", "tools", "skills", "agents", "mcp_bridges", "integrations",
    ):
        assert (TEMPLATES / f"{slug}.html").is_file(), slug
    assert (TEMPLATES / "_overview_strip.html").is_file()


def test_report_motor_section_covers_defining_mitigations(report_text: str):
    motor = report_text.split("## 3. Motor-conflict mitigations")[1].split("## 4.")[0]
    for needle in (
        "motor_lock",
        "subconscious",
        "patrol",
        "tts_only",
        "_guard_motor_paused",
        "BASE",
        "HEAD",
        "ANTENNA",
    ):
        assert needle in motor, f"motor section missing {needle!r}"
    # Cross-check canonical docs still state TTS-only under guard
    modes = (REPO / "docs" / "OPERATIONAL_MODES.md").read_text(encoding="utf-8")
    assert "TTS-only" in modes or "tts_only" in modes


def test_report_tts_section_covers_dual_stack_and_gate(report_text: str):
    tts = report_text.split("## 4. TTS / audio conflict mitigations")[1]
    for needle in (
        "Conversation-agent",
        "Announcement TTS",
        "default",
        "OFF",
        "MediaAudioSink",
        "quiet",
        "optional",
        "tts/gate",
    ):
        assert needle.lower() in tts.lower() or needle in tts, (
            f"TTS section missing {needle!r}"
        )
    gate = (REPO / "reachy_subconscious_expression_app" / "tts" / "gate.py").read_text(
        encoding="utf-8"
    )
    assert "DEFAULT_ENABLED = False" in gate


def test_report_cites_primary_modules(report_text: str):
    for cite in (
        "webui/server.py",
        "docs/OPERATIONAL_MODES.md",
        "docs/STATE_MACHINE.md",
        "core/motor_lock.py",
        "core/motor_groups.py",
        "tts/gate.py",
        "tts/audio_sink.py",
        "subconscious/motion_executor.py",
        "guardian/orchestrator.py",
    ):
        assert cite in report_text, f"report should cite {cite}"
