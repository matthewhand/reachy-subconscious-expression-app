"""Contract tests for M50.3.1 — the unified activations timeline.

The aggregator (``webui.activations.merge_activations``) merges recent
activation EVENTS across subsystems into one newest-first, bounded feed of
``{ts, kind, label, detail, source}`` rows; the FAMILY-tier
``GET /activations`` endpoint exposes it (with a ``window_s`` look-back
filter); and the Signals tab renders a sparkline + a detailed last-~20 list
from it.

What these pin:
  * the merge unions every source (wake fires, announced notifications,
    auto-quiet activations, guardian state transitions), sorts newest-first,
    and bounds to `limit`;
  * each event carries a per-kind ``detail`` dict the list view renders in
    full (notify: message + source + urgency; wake: model + score; quiet:
    rms; state: from -> to);
  * each source is read in isolation — a missing/unreadable/malformed
    contract contributes nothing and never raises;
  * the ``window_s`` filter keeps only events within the look-back window;
  * the endpoint shape + FAMILY auth tier (401 without a token from a LAN
    client in enforce mode, 200 with the token / from loopback) + the
    window range validation (422 out of range);
  * the Signals section renders with the new section id, the quick-nav chip,
    the window selector, the sparkline, and the row/detail testids.

Every contract file is redirected into the test's tmp dir (the established
``test_state_endpoint.py`` pattern) so nothing touches the live robot.

Companion: ``test_activation_history_writers.py`` pins the two new
persistent ledger writers (guardian state transitions + wake fires).
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import activations, server


@pytest.fixture
def client():
    return TestClient(server.app)


# A LAN-shaped client tuple — anything outside auth.LOOPBACK_HOSTS exercises
# the auth check instead of the loopback bypass.
LAN_CLIENT = ("10.0.0.5", 12345)
FAMILY_TOKEN = "fam-token-deadbeef"


# ---- helpers: seed each contract into a tmp file -------------------------


def _seed_wake_events(monkeypatch, tmp_path, rows):
    """Write the M50.3.1 wake-event ledger + redirect the reader at it."""
    p = tmp_path / "wake-event-history.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setenv("REACHY_WAKE_EVENT_HISTORY_FILE", str(p))
    return p


def _seed_notifications(monkeypatch, tmp_path, rows):
    """Write a notifications JSONL queue file + redirect the reader at it."""
    p = tmp_path / "notifications.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(p))
    return p


def _seed_auto_quiet(monkeypatch, tmp_path, rows):
    """Write the M50.2 auto-quiet history JSONL + redirect the reader."""
    p = tmp_path / "auto-quiet-history.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setenv("REACHY_AUTO_QUIET_HISTORY_FILE", str(p))
    return p


def _seed_state_history(monkeypatch, tmp_path, rows):
    """Write the M50.3.1 guardian state-transition ledger + redirect reader."""
    p = tmp_path / "guardian-state-history.jsonl"
    p.write_text("".join(json.dumps(r) + "\n" for r in rows))
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_HISTORY_FILE", str(p))
    return p


def _empty_all(monkeypatch, tmp_path):
    """Point every source at a guaranteed-missing tmp path so a test never
    reads the live robot's files."""
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(tmp_path / "no-notif.jsonl"))
    monkeypatch.setenv(
        "REACHY_AUTO_QUIET_HISTORY_FILE", str(tmp_path / "no-quiet.jsonl"))
    monkeypatch.setenv(
        "REACHY_WAKE_EVENT_HISTORY_FILE", str(tmp_path / "no-wake.jsonl"))
    monkeypatch.setenv(
        "REACHY_GUARDIAN_STATE_HISTORY_FILE", str(tmp_path / "no-state.jsonl"))


# ---- aggregator: merge + sort + bound ------------------------------------


def test_merge_unions_all_sources_newest_first(monkeypatch, tmp_path):
    """Every source contributes; the merge is sorted newest-first."""
    _empty_all(monkeypatch, tmp_path)
    _seed_wake_events(monkeypatch, tmp_path, [
        {"ts": 100.0, "model": "okay_nabu", "score": 0.91, "state": "SLEEPING"},
    ])
    _seed_notifications(monkeypatch, tmp_path, [
        {"id": "n1", "received_at": 90.0, "delivered": True, "delivered_at": 200.0,
         "request": {"message": "dinner ready", "source": "ha:kitchen",
                     "urgency": "normal"}},
    ])
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 150.0, "rms_avg_at_trigger": 0.42, "duration_s": 1800.0,
         "classification": "loud"},
    ])
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": 300.0, "from": "IDLE", "to": "LISTENING", "reason": "wake"},
    ])
    out = activations.merge_activations()
    kinds = [e["kind"] for e in out]
    assert set(kinds) == {"wake", "notify", "quiet", "state"}
    ts = [e["ts"] for e in out]
    assert ts == sorted(ts, reverse=True)
    # newest is the state transition at 300.
    assert out[0]["kind"] == "state" and out[0]["ts"] == 300.0


def test_every_event_carries_a_detail_dict(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_wake_events(monkeypatch, tmp_path, [
        {"ts": 10.0, "model": "okay_nabu", "score": 0.5, "state": "IDLE"}])
    for e in activations.merge_activations():
        assert isinstance(e.get("detail"), dict)


def test_merge_respects_limit_bound(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": float(i), "from": "IDLE", "to": "LISTENING"} for i in range(40)
    ])
    out = activations.merge_activations(limit=5)
    assert len(out) == 5
    # newest-first → the five highest ts.
    assert [e["ts"] for e in out] == [39.0, 38.0, 37.0, 36.0, 35.0]


# ---- per-source shape + detail -------------------------------------------


def test_wake_events_carry_model_and_score(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_wake_events(monkeypatch, tmp_path, [
        {"ts": 10.0, "model": "okay_computer", "score": 0.77, "state": "SLEEPING"}])
    out = activations.merge_activations()
    assert len(out) == 1
    ev = out[0]
    assert ev["kind"] == "wake" and ev["source"] == "wakewords"
    assert "okay_computer" in ev["label"]
    assert ev["detail"]["model"] == "okay_computer"
    assert ev["detail"]["score"] == 0.77
    assert ev["detail"]["state"] == "SLEEPING"


def test_notifications_only_delivered_rows_with_detail(monkeypatch, tmp_path):
    """Only delivered rows surface; detail carries message + source + urgency."""
    _empty_all(monkeypatch, tmp_path)
    _seed_notifications(monkeypatch, tmp_path, [
        {"id": "n1", "received_at": 1.0, "delivered": False,
         "request": {"message": "pending"}},
        {"id": "n2", "received_at": 2.0, "delivered": True, "delivered_at": 50.0,
         "request": {"message": "the bus is late", "source": "agent:cc",
                     "urgency": "high"}},
        # narrator-history row (no id; has aphorism) — skipped.
        {"aphorism": "x", "desire_ids": ["d1"]},
    ])
    out = activations.merge_activations()
    assert len(out) == 1
    ev = out[0]
    assert ev["kind"] == "notify"
    assert ev["detail"]["message"] == "the bus is late"
    assert ev["detail"]["source"] == "agent:cc"
    assert ev["detail"]["urgency"] == "high"


def test_auto_quiet_rows_carry_rms_detail(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 10.0, "rms_avg_at_trigger": 0.55, "duration_s": 1800.0,
         "classification": "very_loud"}])
    out = activations.merge_activations()
    assert len(out) == 1
    ev = out[0]
    assert ev["kind"] == "quiet" and ev["source"] == "ambient-noise-auto"
    assert ev["detail"]["rms_avg_at_trigger"] == 0.55
    assert ev["detail"]["classification"] == "very_loud"


def test_state_transitions_carry_from_to_detail(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": 10.0, "from": "LISTENING", "to": "SPEAKING", "reason": "reply"}])
    out = activations.merge_activations()
    assert len(out) == 1
    ev = out[0]
    assert ev["kind"] == "state" and ev["source"] == "guardian"
    assert ev["detail"]["from"] == "LISTENING"
    assert ev["detail"]["to"] == "SPEAKING"
    assert ev["detail"]["reason"] == "reply"
    assert "LISTENING" in ev["label"] and "SPEAKING" in ev["label"]


# ---- window filter -------------------------------------------------------


def test_window_filters_out_older_events(monkeypatch, tmp_path):
    """since_s keeps only events within the look-back window."""
    import time
    _empty_all(monkeypatch, tmp_path)
    now = time.time()
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": now - 30, "from": "IDLE", "to": "LISTENING"},      # in 1h window
        {"ts": now - 7200, "from": "IDLE", "to": "LISTENING"},    # 2h ago, out
    ])
    inside_1h = activations.merge_activations(since_s=3600)
    assert len(inside_1h) == 1
    inside_6h = activations.merge_activations(since_s=21600)
    assert len(inside_6h) == 2
    # No window → all.
    assert len(activations.merge_activations()) == 2


# ---- failure isolation ---------------------------------------------------


def test_all_sources_missing_yields_empty_feed(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    assert activations.merge_activations() == []


def test_malformed_source_contributes_nothing_not_raises(monkeypatch, tmp_path):
    """A corrupt JSONL line is skipped; the rest of the feed survives."""
    _empty_all(monkeypatch, tmp_path)
    p = tmp_path / "wake-event-history.jsonl"
    p.write_text('{"ts": 10.0, "model": "okay_nabu", "score": 0.5}\n'
                 "{ this is not json }\n"
                 '{"ts": 20.0, "model": "alexa", "score": 0.6}\n')
    monkeypatch.setenv("REACHY_WAKE_EVENT_HISTORY_FILE", str(p))
    out = activations.merge_activations()
    assert len(out) == 2  # the malformed middle line is skipped


def test_one_source_raising_is_isolated(monkeypatch, tmp_path):
    """If a single source-reader raises, the others still contribute."""
    _empty_all(monkeypatch, tmp_path)
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": 10.0, "from": "IDLE", "to": "LISTENING"}])

    def _boom(*a, **k):
        raise RuntimeError("notifications reader exploded")

    monkeypatch.setattr(activations, "_from_notifications", _boom)
    out = activations.merge_activations()
    # state-history still present despite notifications raising.
    assert any(e["kind"] == "state" for e in out)


# ---- endpoint contract ---------------------------------------------------


def test_endpoint_shape_and_keys(client, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_wake_events(monkeypatch, tmp_path, [
        {"ts": 10.0, "model": "okay_nabu", "score": 0.5, "state": "IDLE"}])
    r = client.get("/activations")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"ts_now", "window_s", "count", "events"}
    assert body["window_s"] is None  # default: all history
    assert body["count"] == 1
    ev = body["events"][0]
    assert set(ev.keys()) == {"ts", "kind", "label", "detail", "source"}
    assert isinstance(ev["detail"], dict)


def test_endpoint_respects_limit_query(client, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": float(i), "from": "IDLE", "to": "LISTENING"} for i in range(10)
    ])
    r = client.get("/activations?limit=3")
    assert r.status_code == 200
    assert r.json()["count"] == 3


def test_endpoint_window_s_echoed_and_filters(client, monkeypatch, tmp_path):
    import time
    _empty_all(monkeypatch, tmp_path)
    now = time.time()
    _seed_state_history(monkeypatch, tmp_path, [
        {"ts": now - 30, "from": "IDLE", "to": "LISTENING"},
        {"ts": now - 50000, "from": "IDLE", "to": "LISTENING"},
    ])
    r = client.get("/activations?window_s=3600")
    assert r.status_code == 200
    body = r.json()
    assert body["window_s"] == 3600
    assert body["count"] == 1


def test_endpoint_limit_out_of_range_is_422(client):
    assert client.get("/activations?limit=0").status_code == 422
    assert client.get("/activations?limit=99999").status_code == 422


def test_endpoint_window_out_of_range_is_422(client):
    assert client.get("/activations?window_s=0").status_code == 422
    assert client.get("/activations?window_s=999999").status_code == 422


def test_endpoint_subblock_failure_isolation(client, monkeypatch, tmp_path):
    """If the whole merge raises, the endpoint degrades to an empty feed
    (S._safe default), never 500."""
    _empty_all(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("merge exploded")

    monkeypatch.setattr(activations, "merge_activations", _boom)
    r = client.get("/activations")
    assert r.status_code == 200
    assert r.json()["count"] == 0


# ---- auth tier -----------------------------------------------------------


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", FAMILY_TOKEN)
    yield


@pytest.fixture
def lan_client():
    return TestClient(server.app, client=LAN_CLIENT)


def test_activations_is_family_tier_401_without_token(enforce, lan_client):
    """A LAN client with no token must be rejected — /activations is FAMILY
    (the feed carries announced-notification text + wake fires, a notch above
    the public /state snapshot)."""
    r = lan_client.get("/activations")
    assert r.status_code == 401
    assert "family" in r.json()["detail"]["error"]


def test_activations_200_with_family_token(enforce, lan_client, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    r = lan_client.get("/activations",
                       headers={"Authorization": f"Bearer {FAMILY_TOKEN}"})
    assert r.status_code == 200
    assert r.json()["count"] == 0


def test_activations_passes_from_loopback_without_token(enforce, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    loopback = TestClient(server.app, client=("127.0.0.1", 12345))
    r = loopback.get("/activations")
    assert r.status_code == 200


# ---- Signals template rendering ------------------------------------------


def _signals_html(client) -> str:
    r = client.get("/signals")
    assert r.status_code == 200
    return r.text


def test_signals_section_and_chip_render(client):
    html = _signals_html(client)
    # Section id + heading.
    assert 'id="sec-activations"' in html
    assert "Activations timeline" in html
    # Quick-nav chip matching the section, inside the quick-nav strip.
    nav = html.split('data-testid="signals-quicknav"', 1)[1].split("</nav>", 1)[0]
    assert 'href="#sec-activations"' in nav
    assert ">Activations</a>" in nav


def test_signals_window_selector_and_sparkline_render(client):
    """The 1h/6h/24h window selector + the time-axis sparkline are present."""
    html = _signals_html(client)
    sec = html.split('id="sec-activations"', 1)[1]
    assert 'data-testid="activations-windows"' in sec
    assert 'data-testid="activations-sparkline"' in sec
    # The three window options.
    assert "'1h'" in sec and "'6h'" in sec and "'24h'" in sec
    assert "3600" in sec and "21600" in sec and "86400" in sec


def test_signals_activation_row_testids_present(client):
    html = _signals_html(client)
    for tid in (
        "activations-list", "activation-row", "activation-kind",
        "activation-label", "activation-ago", "activation-detail",
        "activations-empty",
    ):
        assert f'data-testid="{tid}"' in html, tid


def test_signals_activations_reads_endpoint_with_window(client):
    """The section polls the read-only /activations endpoint with window_s."""
    html = _signals_html(client)
    sec = html.split('id="sec-activations"', 1)[1]
    assert "/activations" in sec
    assert "window_s=" in sec
