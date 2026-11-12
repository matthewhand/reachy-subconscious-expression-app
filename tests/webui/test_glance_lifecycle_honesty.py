"""Glance lifecycle honesty — one robotState truth; no NOW/Awake for unknown/offline.

WORK: glance-operator-safety-honesty-3

When guardian is missing or state is unknown/empty:
  * signals.current_state and guardian.state agree on a non-null token ('unknown')
  * resolve_live_mode is not a *confirmed* active lifecycle
  * modeFromLive does not map ''/'unknown' → 'active'
  * badgeFor / modeStatusStrip do not emit bare 'now' for unconfirmed link/state
  * activeHint has an unknown/offline branch before Awake copy
  * overview strip onWs uses the same robotState expression as applyLiveFromPayload
  * active-live chip is not unconditional chip--awake; empty state is gated
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.webui import server, state_source as src
from reachy_subconscious_expression_app.webui.routers import glance as glance_mod

GLANCE_JS = Path(
    "reachy_subconscious_expression_app/webui/static/glance_mode.js"
)
GLANCE_HTML = Path(
    "reachy_subconscious_expression_app/webui/templates/glance.html"
)
OVERVIEW_STRIP = Path(
    "reachy_subconscious_expression_app/webui/templates/_overview_strip.html"
)


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate_guardian(tmp_path, monkeypatch):
    """Point guardian live-contract at an empty tmp path (missing file)."""
    monkeypatch.setenv(
        "REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json")
    )
    return tmp_path


# ---------------------------------------------------------------------------
# (1) GET /state + signals_snapshot: one non-null lifecycle token
# ---------------------------------------------------------------------------


def test_state_signals_and_guardian_agree_on_unknown_when_missing(client):
    """Missing guardian file → both surfaces emit 'unknown', never null/empty."""
    body = client.get("/state").json()
    g_state = (body.get("guardian") or {}).get("state")
    assert g_state is not None
    assert str(g_state).lower() == "unknown"

    snap = src.signals_snapshot()
    sig_state = snap.get("current_state")
    assert sig_state is not None, (
        "signals.current_state must not be null when guardian is missing "
        "(match _state_guardian → 'unknown')"
    )
    assert str(sig_state).lower() == "unknown"
    assert str(sig_state).lower() == str(g_state).lower()


def test_state_signals_and_guardian_agree_on_empty_state_token(client, tmp_path):
    """Guardian file present but state empty/missing → still 'unknown' both ways."""
    p = tmp_path / "guardian.json"
    p.write_text('{"wake_word_armed": true}', encoding="utf-8")
    body = client.get("/state").json()
    g_state = str((body.get("guardian") or {}).get("state") or "").lower()
    assert g_state == "unknown"
    sig_state = str(src.signals_snapshot().get("current_state") or "").lower()
    assert sig_state == "unknown"


def test_guard_and_estop_flags_match_the_live_guardian(client, monkeypatch):
    live_contracts.write_guardian_state("IDLE", guard_mode_engaged=True, motor_estop=True)
    conscious = {"alive": False, "last_heartbeat_ts": None, "session_id": "stale"}
    monkeypatch.setattr(server, "_state_conscious", lambda: conscious)
    state = client.get("/state").json()
    assert state["guardian"]["guard_mode_engaged"] is True
    assert state["guardian"]["motor_estop"] is True
    with client.websocket_connect("/ws/state") as socket:
        live = socket.receive_json()
    assert live["guardian"]["motor_estop"] is True
    assert live["signals"]["guard_mode_engaged"] is True
    assert live["conscious"] == conscious


def test_state_signals_tracks_confirmed_guardian_lifecycle(client):
    live_contracts.write_guardian_state("LISTENING", wake_word_armed=True)
    body = client.get("/state").json()
    g = str((body.get("guardian") or {}).get("state") or "")
    sig = str(src.signals_snapshot().get("current_state") or "")
    assert g.upper() == "LISTENING"
    assert sig.upper() == "LISTENING"


# ---------------------------------------------------------------------------
# (2) resolve_live_mode — not a confirmed 'active' for missing/unknown
# ---------------------------------------------------------------------------


def test_resolve_live_mode_not_confirmed_active_when_missing():
    live = glance_mod.resolve_live_mode()
    # Panel may still open Active via a separate default, but the resolver
    # itself must not claim a confirmed active lifecycle.
    assert live != "active", (
        "resolve_live_mode() must not default missing/unknown guardian to "
        "confirmed 'active' (panel default is separate)"
    )
    assert live in (None, "", "unknown") or live is False


def test_resolve_live_mode_not_confirmed_active_for_unknown_token(tmp_path):
    live_contracts.write_guardian_state("unknown", wake_word_armed=False)
    live = glance_mod.resolve_live_mode()
    assert live != "active"


def test_resolve_live_mode_maps_confirmed_tokens():
    live_contracts.write_guardian_state("SLEEPING", wake_word_armed=True)
    assert glance_mod.resolve_live_mode() == "sleep"
    live_contracts.write_guardian_state("IDLE", wake_word_armed=True)
    assert glance_mod.resolve_live_mode() == "active"
    live_contracts.write_guardian_state(
        "IDLE", wake_word_armed=True, guard_mode_engaged=True
    )
    assert glance_mod.resolve_live_mode() == "guard"


def test_glance_panel_defaults_active_when_unconfirmed(client):
    """SSR panel may open Active without claiming liveMode is confirmed."""
    html = client.get("/glance").text
    # Panel still usable
    assert 'data-testid="mode-wake"' in html or "operatingMode(" in html
    # Confirmed live seed must not hard-code active when guardian is unknown
    # (initial_live_mode null/absent, or liveMode not seeded from panel alone).
    js = GLANCE_JS.read_text(encoding="utf-8")
    # liveMode seed must not blindly copy panel start when unconfirmed
    assert re.search(
        r"liveMode:\s*\(start\s*!==\s*['\"]puppet['\"]\)\s*\?\s*start\s*:\s*['\"]active['\"]",
        js,
    ) is None, (
        "liveMode must not seed from panel start alone "
        "(that marks unknown as confirmed Active)"
    )


# ---------------------------------------------------------------------------
# (3) glance_mode.js source contracts
# ---------------------------------------------------------------------------


def _fn_body(src_text: str, name: str, window: int = 900) -> str:
    # Prefer method *definitions* (opening brace) over call sites.
    for needle in (
        f"{name}(st) {{",
        f"{name}(m) {{",
        f"{name}() {{",
        f"{name}(st)",
        f"{name}(m)",
        f"{name}(",
    ):
        i = src_text.find(needle)
        if i >= 0:
            return src_text[i : i + window]
    raise AssertionError(f"missing {name}(")


def test_mode_from_live_does_not_map_unknown_or_empty_to_active():
    js = GLANCE_JS.read_text(encoding="utf-8")
    body = _fn_body(js, "modeFromLive", 1200)
    # Must not use bare `if (s) return 'active'` for any truthy token
    assert re.search(r"if\s*\(\s*s\s*\)\s*return\s*['\"]active['\"]", body) is None, (
        "modeFromLive must not map every truthy state (incl. 'unknown') to 'active'"
    )
    assert "unknown" in body.lower()
    # Explicit allow-list of active lifecycle tokens
    for tok in ("idle", "listening", "thinking", "speaking", "muted"):
        assert tok in body.lower(), f"modeFromLive should allow-list {tok!r}"


def test_badge_for_and_mode_status_strip_gate_now_on_confirmed_lifecycle():
    js = GLANCE_JS.read_text(encoding="utf-8")
    badge = _fn_body(js, "badgeFor", 600)
    strip = _fn_body(js, "modeStatusStrip", 700)
    # 'now' must be gated on confirmed lifecycle (not bare liveMode===mode)
    combined = badge + "\n" + strip
    assert "unknown" in combined.lower() or "lifecycle" in combined.lower() or "confirm" in combined.lower() or "wsConnected" in combined or "robotState" in combined
    # badgeFor must refuse 'now' when robotState is unknown/empty
    assert (
        "unknown" in badge.lower()
        or "lifecycleConfirmed" in badge
        or "_lifecycle" in badge
        or "robotState" in badge
    ), "badgeFor must consult robotState / confirmation before emitting 'now'"


def test_active_hint_has_unknown_offline_branch_before_awake():
    js = GLANCE_JS.read_text(encoding="utf-8")
    body = _fn_body(js, "activeHint", 800)
    awake_i = body.lower().find("awake")
    assert awake_i > 0, "activeHint should still describe Awake when confirmed"
    # Unknown/offline branch must appear before Awake copy
    unk_markers = ("unknown", "offline", "connecting", "unconfirmed", "not connected")
    pre = body[:awake_i].lower()
    assert any(m in pre for m in unk_markers), (
        "activeHint must branch on unknown/offline before the Awake copy"
    )


# ---------------------------------------------------------------------------
# (4) overview strip onWs matches applyLiveFromPayload robotState expression
# ---------------------------------------------------------------------------


def test_overview_strip_onws_uses_same_robot_state_expression():
    overview = OVERVIEW_STRIP.read_text(encoding="utf-8")
    js = GLANCE_JS.read_text(encoding="utf-8")
    # Canonical expression: sig.current_state || guardian.state
    assert "guardian" in overview
    assert "current_state" in overview
    # Method body (not the @ws-state-update attribute)
    i = overview.find("onWs(st)")
    assert i > 0, "overviewStrip must define onWs(st)"
    onws = overview[i : i + 500]
    assert "guardian" in onws, (
        "overviewStrip.onWs must fall back to guardian.state like applyLiveFromPayload"
    )
    assert "current_state" in onws
    # Same shape as glance_mode applyLiveFromPayload
    apply = _fn_body(js, "applyLiveFromPayload", 300)
    assert "sig.current_state" in apply or "current_state" in apply
    assert "guardian" in apply


# ---------------------------------------------------------------------------
# (5) glance.html active-live chip / empty not unconditional Awake
# ---------------------------------------------------------------------------


def test_active_live_state_chip_not_unconditional_chip_awake():
    html = GLANCE_HTML.read_text(encoding="utf-8")
    # Locate active-live-state binding
    i = html.find('data-testid="active-live-state"')
    assert i > 0
    chunk = html[max(0, i - 120) : i + 200]
    # Must not be a ternary that always ends in chip--awake with no unknown path
    assert ":class=" in chunk or "class=" in chunk
    # Unconditional second branch chip--awake without a helper is the bug
    if "chip--awake" in chunk and "chatLive()" in chunk:
        # Allowed only if class comes from a helper that can emit neutral/warn
        assert (
            "activeLiveChipClass" in chunk
            or "liveChipClass" in chunk
            or "chipClass" in chunk
            or "unknown" in chunk.lower()
        ), (
            "active-live-state must not hardcode chip--awake for all non-chatLive states"
        )


def test_active_live_empty_not_hardcoded_awake_without_gate():
    html = GLANCE_HTML.read_text(encoding="utf-8")
    i = html.find('data-testid="active-live-empty"')
    assert i > 0
    chunk = html[i : i + 450]
    # Empty block must gate on confirmed live / robotState, or bind dynamic copy
    has_dynamic = "x-text=" in chunk or "activeEmpty" in chunk or "activeLiveEmpty" in chunk
    has_gate = (
        "robotState" in chunk
        or "unknown" in chunk.lower()
        or "lifecycle" in chunk.lower()
        or "liveConfirmed" in chunk
        or "chatLive" in chunk and "idle" in chunk
    )
    # Static sole Awake sentence without gate is the honesty bug
    if "Awake" in chunk and "x-text=" not in chunk:
        assert "robotState" in chunk or "idle" in chunk, (
            "active-live-empty hardcodes Awake without a live-confirmed gate"
        )
    assert has_dynamic or has_gate
