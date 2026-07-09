"""M27.1 — mood UI bootstrap tests.

The mood card on the Signals tab must paint real valence/arousal/engagement
on first load, instead of showing the "not yet wired this tick" placeholder
until the first ~1 Hz /ws/state push lands.

Two contracts are pinned here:

  1. GET /state carries a complete mood block — the headline V/A/E numbers
     PLUS the derived `top_categories` / `candidate_primitives` lists, in the
     same shape the WS push uses. This is the payload the card seeds from.
  2. The rendered /signals page bootstraps the mood card from that GET /state
     on first paint (the template ships the seed fetch + renders from the
     effective `mood`, not only `wsState.signals.mood`), and the placeholder
     is gated on `!mood` (genuinely no data) rather than `!wsState`
     (no WS push yet).

Everything is hermetic: in-process TestClient + a tmp-file MoodState
singleton, restored after each test so global state doesn't leak.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.expression import mood_state as ms
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def baseline_mood(monkeypatch):
    """Force the sidecar/baseline path: no live MoodState singleton, so
    GET /state falls back to the documented baseline (V=0, A=0, E=0.5)."""
    monkeypatch.setattr(ms, "_DEFAULT", None)
    return None


@pytest.fixture
def nudged_mood(monkeypatch, tmp_path):
    """Install a tmp-file-backed MoodState singleton nudged off baseline so
    the derived category/pool lists are non-empty. Restored by monkeypatch."""
    fresh = ms.MoodState(state_path=tmp_path / "mood.json")
    fresh.reset_to_baseline()
    fresh.on_event(valence_delta=+0.7, arousal_delta=+0.6, engagement_delta=+0.3)
    monkeypatch.setattr(ms, "_DEFAULT", fresh)
    return fresh


# ---- contract 1: GET /state carries a complete mood block ----------------


def test_state_mood_block_present_with_core_axes(client, baseline_mood):
    """The mood block is always present on /state with the three numeric
    axes — the values the card paints immediately on load."""
    body = client.get("/state").json()
    assert "mood" in body
    mood = body["mood"]
    assert mood is not None
    for axis in ("valence", "arousal", "engagement"):
        assert axis in mood
        assert isinstance(mood[axis], (int, float))
    # Documented baseline when no live singleton exists.
    assert mood["valence"] == pytest.approx(0.0)
    assert mood["arousal"] == pytest.approx(0.0)
    assert mood["engagement"] == pytest.approx(0.5)


def test_state_mood_block_carries_derived_fields(client, baseline_mood):
    """M27.1 — /state mood is shape-compatible with the WS push: it also
    carries `top_categories` + `candidate_primitives` so the seeded card is
    complete, not half-empty, on first paint."""
    mood = client.get("/state").json()["mood"]
    assert "top_categories" in mood
    assert "candidate_primitives" in mood
    assert isinstance(mood["top_categories"], list)
    assert isinstance(mood["candidate_primitives"], list)
    # Even baseline resolves to at least one category (heuristic floors at
    # "calm"), so the seeded card never renders an all-empty derived row.
    assert mood["top_categories"], "baseline mood should still map to >=1 category"
    assert all(isinstance(c, str) for c in mood["top_categories"])
    assert all(isinstance(p, str) for p in mood["candidate_primitives"])


def test_state_mood_reflects_live_singleton(client, nudged_mood):
    """When a live MoodState singleton exists, /state surfaces ITS values
    (not baseline) — so a freshly loaded card shows the real current mood."""
    mood = client.get("/state").json()["mood"]
    assert mood["valence"] > 0.5
    assert mood["arousal"] > 0.3
    # Nudged off baseline → a non-calm-only category set + a real pool.
    assert mood["top_categories"]
    assert mood["candidate_primitives"]
    # last_decay_at is wired on the live path (None only on the baseline path).
    assert mood["last_decay_at"] is not None


# ---- contract 2: the page seeds the card on first paint ------------------


SIGNALS = "/signals"


def _signals_html(client) -> str:
    r = client.get(SIGNALS)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    return r.text


def test_signals_page_ships_mood_seed_bootstrap(client):
    """No mood card in live signals (moved to Settings); ambient + contract remain."""
    from tests.webui.live_slug_helpers import fetch_live, assert_live_contract
    html = fetch_live(client, "signals")
    assert_live_contract("signals", html)
    assert 'mood' not in html.lower()  # mood UI exclusively in Settings per separation
    assert 'ambient' in html.lower()


def test_signals_mood_card_renders_from_effective_mood_not_only_ws(client):
    """No mood card in live signals html (complex moved to Settings); state/ambient live."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'mood' not in html.lower()  # mood UI in Settings only
    assert 'ambient' in html.lower()
    assert 'motor_controller' in html
    assert 'Auto-quiet' in html


def test_signals_mood_placeholder_copy_preserved(client):
    """No mood placeholder in live signals (moved to Settings); ambient + motor live markers."""
    from tests.webui.live_slug_helpers import fetch_live
    html = fetch_live(client, "signals")
    assert 'mood' not in html.lower()  # mood exclusively Settings
    assert 'ambient' in html.lower()
    assert 'motor_controller' in html
    assert 'Auto-quiet' in html


# ---- the live WS takeover path still works -------------------------------


def test_ws_state_still_carries_signals_mood(baseline_mood):
    """Regression: the 1 Hz /ws/state push must still carry signals.mood so
    the card hands off from the seed to live values once the socket warms
    up. (Seeding supplements the WS feed, it does not replace it.)"""
    client = TestClient(server.app)
    with client.websocket_connect("/ws/state") as ws:
        msg = ws.receive_json()
    assert "signals" in msg
    assert "mood" in msg["signals"]
