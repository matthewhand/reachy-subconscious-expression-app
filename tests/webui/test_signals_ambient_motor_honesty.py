"""Signals ambient chip + motor honesty (operator safety).

Pins two contracts on the slim /signals page:

1. Ambient live chip branches on ``amb.suppressed`` and surfaces
   "muted: conv active" (or equivalent) instead of coercing null RMS → 0.000
   via ``(amb.rms_now||0)`` alone.
2. Motor line never SSR-prints ``Motor: None`` when
   ``current_primitive`` is JSON null; shows ``idle`` (or operator idle label).
   Playing name still renders. Prefer Alpine ``x-text`` / ``load()`` that
   reads subconscious so the 3s poll refreshes the label.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

SIGNALS = "/signals"
TMPL = (
    Path(__file__).resolve().parents[2]
    / "reachy_subconscious_expression_app"
    / "webui"
    / "templates"
    / "signals.html"
)


@pytest.fixture
def client():
    return TestClient(server.app)


def _signals_html(client) -> str:
    r = client.get(SIGNALS)
    assert r.status_code == 200
    assert "text/html" in r.headers.get("content-type", "")
    return r.text


def _template_src() -> str:
    return TMPL.read_text(encoding="utf-8")


def _motor_file_payload(**overrides) -> dict:
    base = {
        "ts": time.time(),
        "current_primitive": None,
        "kind": None,
        "started_at": None,
        "duration_s": None,
        "motors_at_rest": True,
        "queue_depth": 0,
        "completed_count": 0,
        "last_completed_at": None,
    }
    base.update(overrides)
    return base


# ---- (1) ambient chip honesty ---------------------------------------------


def test_ambient_chip_branches_on_suppressed_not_sole_rms_coerce():
    """Template x-text must guard suppressed and not solely use rms||0."""
    src = _template_src()
    # Must branch on suppressed flag for the ambient chip.
    assert "amb.suppressed" in src or "suppressed" in src
    # Must include muted / conv-active operator wording in the chip branch.
    muted = re.search(
        r"muted\s*:\s*conv\s*active|muted.*conv|conv\s*active",
        src,
        re.IGNORECASE,
    )
    assert muted, "ambient chip must include muted/conv-active wording when suppressed"
    # Must not be the sole RMS path without a suppressed guard:
    # reject a chip that only does (amb.rms_now||0) with no suppressed branch.
    sole_coerce = re.search(
        r"x-text\s*=\s*[\"'][^\"']*amb\.rms_now\s*\|\|\s*0[^\"']*[\"']",
        src,
    )
    if sole_coerce:
        # If ||0 appears, suppressed must still be in the same x-text expression
        # (branch first). Bare sole coerce without suppressed is the failure mode.
        expr = sole_coerce.group(0)
        assert "suppressed" in expr, (
            "ambient chip uses (amb.rms_now||0) without amb.suppressed branch"
        )


def test_ambient_chip_rendered_page_carries_suppressed_branch(client):
    """Rendered /signals keeps the suppressed-aware ambient chip source."""
    html = _signals_html(client)
    assert 'data-testid="signals-ambient-live"' in html
    assert "suppressed" in html
    assert re.search(r"muted|conv\s*active", html, re.IGNORECASE)


# ---- (2) motor never prints None ------------------------------------------


def test_motor_null_primitive_shows_idle_not_none(client, monkeypatch, tmp_path):
    """current_primitive=null must not SSR as 'Motor: None'; idle label instead."""
    path = tmp_path / "motor-state.json"
    path.write_text(json.dumps(_motor_file_payload(current_primitive=None)))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(path))

    html = _signals_html(client)
    assert "Motor: None" not in html
    # Operator idle label in the motor testid region.
    m = re.search(
        r'data-testid=["\']signals-motor["\'][\s\S]{0,400}',
        html,
    )
    assert m, "signals-motor testid missing"
    region = m.group(0)
    assert "None" not in region or re.search(r"\bidle\b", region, re.IGNORECASE)
    assert re.search(r"\bidle\b", region, re.IGNORECASE), (
        f"expected idle label in motor region, got: {region!r}"
    )


def test_motor_playing_primitive_name_still_renders(client, monkeypatch, tmp_path):
    """When a primitive is playing, its name still appears in the motor line."""
    path = tmp_path / "motor-state.json"
    path.write_text(
        json.dumps(
            _motor_file_payload(
                current_primitive="welcoming1",
                kind="emotion",
                started_at=time.monotonic() - 0.2,
                duration_s=2.0,
                motors_at_rest=False,
            )
        )
    )
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(path))

    html = _signals_html(client)
    assert "Motor: None" not in html
    m = re.search(
        r'data-testid=["\']signals-motor["\'][\s\S]{0,500}',
        html,
    )
    assert m, "signals-motor testid missing"
    assert "welcoming1" in m.group(0)


# ---- (3) optional: Alpine refresh path ------------------------------------


def test_motor_span_has_alpine_or_load_reads_subconscious():
    """Motor label can refresh via Alpine x-text or load() from /state."""
    src = _template_src()
    has_xtext = bool(
        re.search(
            r'data-testid=["\']signals-motor["\'][\s\S]{0,300}x-text\s*=',
            src,
        )
        or re.search(r"motorPrim|motor_prim|x-text\s*=\s*[\"'][^\"']*motor", src)
    )
    load_reads_motor = bool(
        re.search(
            r"subconscious|motor_controller|current_primitive|motorPrim",
            src,
        )
        and "load(" in src
    )
    assert has_xtext or load_reads_motor, (
        "motor span should use Alpine x-text and/or load() reading "
        "subconscious/motor_controller for 3s refresh"
    )
