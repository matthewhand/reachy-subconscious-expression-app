"""Signals blurb IA: honest homes for ambient thresholds and 2D HUD.

The slim Signals page is monitoring-only. Class thresholds are not under
Settings → Core & behaviour (and there is no Signals threshold editor);
the 2D HUD registry toggle lives under Settings → Display.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import settings_registry as reg


@pytest.fixture
def client():
    return TestClient(server.app)


def _signals_blurb(client) -> str:
    r = client.get("/signals")
    assert r.status_code == 200
    m = re.search(
        r'data-testid="signals-blurb"[^>]*>(.*?)</p>',
        r.text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    assert m, "signals-blurb testid missing from /signals"
    # strip tags for plain-text claims
    return re.sub(r"<[^>]+>", " ", m.group(1))


def test_signals_blurb_does_not_claim_thresholds_under_core_behaviour(client):
    """Thresholds must not be pointed at Settings → Core & behaviour."""
    blurb = _signals_blurb(client)
    lower = re.sub(r"\s+", " ", blurb.lower())
    # Broken copy said thresholds live under Core & behaviour together with HUD.
    assert "core" not in lower or "behaviour" not in lower or "threshold" not in lower
    # Stronger: no phrase pairing thresholds with Core/behaviour homes.
    assert not re.search(
        r"threshold[s]?[^.]{0,80}(core\s*&\s*behaviour|core and behaviour|behaviour)",
        lower,
    )
    assert not re.search(
        r"(core\s*&\s*behaviour|core and behaviour)[^.]{0,80}threshold",
        lower,
    )


def test_signals_blurb_2d_hud_points_to_display_not_behaviour(client):
    """If the blurb mentions 2D HUD, it must point at Display / Settings Display."""
    r = client.get("/signals")
    assert r.status_code == 200
    m = re.search(
        r'data-testid="signals-blurb"[^>]*>(.*?)</p>',
        r.text,
        flags=re.DOTALL | re.IGNORECASE,
    )
    assert m
    raw = m.group(1)
    blurb_text = re.sub(r"<[^>]+>", " ", raw)
    lower = re.sub(r"\s+", " ", blurb_text.lower())
    if "2d hud" not in lower and "hud" not in lower:
        pytest.skip("blurb does not mention 2D HUD")
    # Must not claim HUD under Behaviour / Core & behaviour.
    assert "core" not in lower or "behaviour" not in lower
    assert not re.search(
        r"(2d\s*hud|hud)[^.]{0,100}(core\s*&\s*behaviour|behaviour)",
        lower,
    )
    # Honest home: Display (link or plain text).
    assert "display" in lower


def test_antenna_help_does_not_send_thresholds_to_signals_tab_without_editor():
    """Antenna Setting help must not say thresholds live on Signals unless an editor exists."""
    antenna = reg.by_key("antenna")
    assert antenna is not None
    help_text = (antenna.help or "").lower()
    # No threshold editor on the slim Signals page → do not claim "Signals tab".
    if "threshold" in help_text:
        assert "signals tab" not in help_text
        assert "signals page" not in help_text


def test_settings_still_has_display_section(client):
    """GET /settings still exposes the Display section accordion."""
    r = client.get("/settings")
    assert r.status_code == 200
    assert 'data-testid="settings-section-display"' in r.text
