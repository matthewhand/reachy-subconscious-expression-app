"""Contract tests for M50.3.1 — the unified activations timeline.

The aggregator (``webui.activations.merge_activations``) merges recent
activation EVENTS across subsystems into one newest-first, bounded feed of
``{ts, kind, label, source}`` rows; the FAMILY-tier ``GET /activations``
endpoint exposes it; and the Signals tab renders a compact colour-coded
strip from it.

What these pin:
  * the merge unions every source, sorts newest-first, and bounds to `limit`;
  * each source is read in isolation — a missing/unreadable/malformed
    contract contributes nothing and never raises;
  * the endpoint shape + FAMILY auth tier (401 without a token from a LAN
    client in enforce mode, 200 with the token / from loopback);
  * the Signals section renders with the new section id, the quick-nav chip,
    and the row testids.

Every contract file is redirected into the test's tmp dir (the established
``test_state_endpoint.py`` pattern) so nothing touches the live robot.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app import live_contracts
from reachy_subconscious_expression_app.webui import activations, server


@pytest.fixture
def client():
    return TestClient(server.app)


# A LAN-shaped client tuple — anything outside auth.LOOPBACK_HOSTS exercises
# the auth check instead of the loopback bypass.
LAN_CLIENT = ("10.0.0.5", 12345)
FAMILY_TOKEN = "fam-token-deadbeef"


# ---- helpers: seed each contract into a tmp file -------------------------


def _seed_transcript(monkeypatch, tmp_path, events):
    """Write a transcript JSONL + point live_contracts at it."""
    p = tmp_path / "transcript.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in events))
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(p))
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


def _seed_guardian(monkeypatch, tmp_path, **fields):
    """Write a guardian-state snapshot to an explicit tmp path + redirect the
    reader at it (never the live /tmp default). Writes through live_contracts
    so the producer/reader path stays in lockstep."""
    p = tmp_path / "guardian-state.json"
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(p))
    live_contracts.write_guardian_state(
        fields.get("state", "IDLE"),
        wake_word_armed=fields.get("wake_word_armed", True),
        since_ts=fields.get("since_ts"),
        guard_mode_engaged=fields.get("guard_mode_engaged", False),
        path=p,
    )
    return p


def _empty_all(monkeypatch, tmp_path):
    """Point every source at a guaranteed-missing tmp path (guardian +
    transcript are already isolated by conftest, but to a possibly-present
    tmp file; override notifications + auto-quiet, which conftest does not
    isolate, so a test never reads the live robot's files)."""
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(tmp_path / "no-notif.jsonl"))
    monkeypatch.setenv(
        "REACHY_AUTO_QUIET_HISTORY_FILE", str(tmp_path / "no-quiet.jsonl"))
    monkeypatch.setenv(
        "REACHY_TRANSCRIPT_FILE", str(tmp_path / "no-transcript.jsonl"))
    monkeypatch.setenv(
        "REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "no-guardian.json"))


# ---- aggregator: merge + sort + bound ------------------------------------


def test_merge_unions_all_sources_newest_first(monkeypatch, tmp_path):
    """Every source contributes, and the merged feed is sorted newest-first
    by ts across sources."""
    _seed_transcript(monkeypatch, tmp_path, [
        {"ts": 100.0, "role": "user", "text": "turn on the lights"},
    ])
    _seed_notifications(monkeypatch, tmp_path, [
        {"id": "n1", "received_at": 200.0, "delivered": True,
         "delivered_at": 300.0, "request": {"message": "dinner is ready"}},
    ])
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 200.0, "classification": "loud",
         "rms_avg_at_trigger": 0.4, "duration_s": 30.0},
    ])
    _seed_guardian(monkeypatch, tmp_path, state="LISTENING", since_ts=400.0)

    events = activations.merge_activations(limit=50)
    tss = [e["ts"] for e in events]
    assert tss == sorted(tss, reverse=True), f"not newest-first: {tss}"

    sources = {e["source"] for e in events}
    assert {"transcript", "notifications", "ambient-noise-auto", "guardian"} <= sources
    # The newest event (guardian @400) leads.
    assert events[0]["ts"] == 400.0 and events[0]["source"] == "guardian"
    # Each row has the normalised shape.
    for e in events:
        assert set(e.keys()) == {"ts", "kind", "label", "source"}
        assert isinstance(e["ts"], float)
        assert isinstance(e["label"], str) and e["label"]


def test_merge_respects_limit_bound(monkeypatch, tmp_path):
    """The feed is bounded to `limit`, keeping the newest events."""
    _empty_all(monkeypatch, tmp_path)
    _seed_transcript(monkeypatch, tmp_path, [
        {"ts": float(i), "role": "user", "text": f"u{i}"} for i in range(60)
    ])
    events = activations.merge_activations(limit=10)
    assert len(events) == 10
    # Newest ten (ts 59..50), in descending order.
    assert [e["ts"] for e in events] == [float(i) for i in range(59, 49, -1)]


def test_transcript_user_rows_become_wake_events(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_transcript(monkeypatch, tmp_path, [
        {"ts": 10.0, "role": "user", "text": "hey reachy"},
        {"ts": 11.0, "role": "assistant", "text": "hello",
         "announce_text": "Hello there"},
    ])
    events = activations.merge_activations()
    heard = next(e for e in events if e["kind"] == "wake")
    assert "heard: hey reachy" == heard["label"]
    assert heard["source"] == "transcript"
    spoke = next(e for e in events if e["label"].startswith("spoke:"))
    assert "Hello there" in spoke["label"]


def test_notifications_only_delivered_rows_with_delivered_at(
    monkeypatch, tmp_path,
):
    """Undelivered rows, narrator-history rows, and delivered rows missing a
    delivered_at are all excluded; delivered rows surface as notify events."""
    _empty_all(monkeypatch, tmp_path)
    _seed_notifications(monkeypatch, tmp_path, [
        {"id": "a", "received_at": 1.0, "delivered": False,
         "request": {"message": "pending"}},                       # excluded
        {"id": "b", "received_at": 2.0, "delivered": True,
         "delivered_at": 50.0, "request": {"message": "announced one"}},
        {"id": "c", "received_at": 3.0, "delivered": True,
         "request": {"message": "no timestamp"}},                  # excluded
        {"ts": 4.0, "desire_ids": [1], "aphorism": "narrator"},    # excluded
    ])
    events = activations.merge_activations()
    assert len(events) == 1
    assert events[0]["kind"] == "notify"
    assert events[0]["source"] == "notifications"
    assert "announced one" in events[0]["label"]
    assert events[0]["ts"] == 50.0


def test_auto_quiet_rows_become_quiet_events(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 70.0, "classification": "very_loud",
         "rms_avg_at_trigger": 0.6, "duration_s": 45.0},
    ])
    events = activations.merge_activations()
    assert len(events) == 1
    assert events[0]["kind"] == "quiet"
    assert events[0]["source"] == "ambient-noise-auto"
    assert "very_loud" in events[0]["label"]


def test_guardian_contributes_state_and_guard_when_engaged(
    monkeypatch, tmp_path,
):
    """The guardian snapshot yields the current state transition AND a guard
    event when guard mode is engaged — both timestamped by since_ts."""
    _empty_all(monkeypatch, tmp_path)
    _seed_guardian(
        monkeypatch, tmp_path, state="SPEAKING",
        since_ts=500.0, guard_mode_engaged=True)
    events = activations.merge_activations()
    kinds = {e["kind"]: e for e in events}
    assert "state" in kinds and "guard" in kinds
    assert kinds["state"]["ts"] == 500.0
    assert "SPEAKING" in kinds["state"]["label"]
    assert kinds["guard"]["label"] == "guard engaged"
    assert all(e["source"] == "guardian" for e in events)


def test_guardian_no_guard_event_when_disengaged(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_guardian(
        monkeypatch, tmp_path, state="IDLE",
        since_ts=600.0, guard_mode_engaged=False)
    events = activations.merge_activations()
    assert all(e["kind"] != "guard" for e in events)
    assert any(e["kind"] == "state" for e in events)


# ---- failure isolation: missing / malformed sources degrade --------------


def test_all_sources_missing_yields_empty_feed(monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    assert activations.merge_activations() == []


def test_malformed_source_contributes_nothing_not_raises(monkeypatch, tmp_path):
    """A corrupt contract file degrades to no rows from that source — the
    other sources still merge, and nothing raises."""
    _empty_all(monkeypatch, tmp_path)
    # Corrupt notifications file (garbage lines), valid auto-quiet.
    np = tmp_path / "notifications.jsonl"
    np.write_text("not json\n{also not\n")
    monkeypatch.setenv("REACHY_NOTIFICATIONS_PATH", str(np))
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 5.0, "classification": "loud"},
    ])
    events = activations.merge_activations()
    assert [e["source"] for e in events] == ["ambient-noise-auto"]


def test_one_source_raising_is_isolated(monkeypatch, tmp_path):
    """If a single source-reader raises, the merge swallows it and still
    returns the other sources' events (the _safe_source contract)."""
    _empty_all(monkeypatch, tmp_path)
    _seed_auto_quiet(monkeypatch, tmp_path, [{"ts": 9.0, "classification": "loud"}])

    def _boom():
        raise RuntimeError("transcript reader blew up")

    monkeypatch.setattr(activations, "_from_transcript", _boom)
    events = activations.merge_activations()
    assert [e["source"] for e in events] == ["ambient-noise-auto"]


# ---- endpoint contract ---------------------------------------------------


def test_endpoint_shape_and_keys(client, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_auto_quiet(monkeypatch, tmp_path, [
        {"ts": 12.0, "classification": "loud"},
    ])
    r = client.get("/activations")
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {"ts_now", "count", "events"}
    assert isinstance(body["ts_now"], (int, float))
    assert body["count"] == len(body["events"]) == 1
    ev = body["events"][0]
    assert set(ev.keys()) == {"ts", "kind", "label", "source"}
    assert ev["source"] == "ambient-noise-auto"


def test_endpoint_respects_limit_query(client, monkeypatch, tmp_path):
    _empty_all(monkeypatch, tmp_path)
    _seed_transcript(monkeypatch, tmp_path, [
        {"ts": float(i), "role": "user", "text": f"u{i}"} for i in range(20)
    ])
    r = client.get("/activations?limit=3")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 3
    assert [e["ts"] for e in body["events"]] == [19.0, 18.0, 17.0]


def test_endpoint_limit_out_of_range_is_422(client):
    assert client.get("/activations?limit=0").status_code == 422
    assert client.get("/activations?limit=99999").status_code == 422


def test_endpoint_subblock_failure_isolation(client, monkeypatch, tmp_path):
    """If the aggregator itself blows up, the route returns an empty feed
    (200) rather than a 500 — the S._safe wrap."""
    _empty_all(monkeypatch, tmp_path)

    def _boom(*a, **k):
        raise RuntimeError("merge blew up")

    monkeypatch.setattr(activations, "merge_activations", _boom)
    r = client.get("/activations")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 0 and body["events"] == []
    assert isinstance(body["ts_now"], (int, float))


# ---- auth tier (FAMILY) --------------------------------------------------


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
    (the feed carries heard text + announced notifications, a notch above the
    public /state snapshot)."""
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


def test_signals_activation_row_testids_present(client):
    html = _signals_html(client)
    for tid in (
        "activations-list", "activation-row", "activation-kind",
        "activation-label", "activation-ago", "activations-empty",
    ):
        assert f'data-testid="{tid}"' in html, tid


def test_signals_activations_reads_endpoint(client):
    """The section polls the read-only /activations endpoint."""
    html = _signals_html(client)
    sec = html.split('id="sec-activations"', 1)[1]
    assert "/activations" in sec
