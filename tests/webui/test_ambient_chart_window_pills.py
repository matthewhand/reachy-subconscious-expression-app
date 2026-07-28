"""Operator-safety: ambient chart WINDOW_PILLS must not offer 6 h.

``GET /ambient_noise/history`` rejects ``since_s > 18000`` (5 h) with 422.
The chart UI used to ship a ``6 h`` pill (``s: 21600``) with a misleading
"capped server-side" comment — the server rejects, it does not clamp —
so picking that pill always produced a failed chart fetch.

Pins:

* Every ``WINDOW_PILLS`` entry has ``s <= 18000``.
* No pill with ``s: 21600`` or label ``6 h``.
* The API still returns 422 for ``since_s=21600`` (contract unchanged).
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server

_MAX_SINCE_S = 18000  # 5 h — server Query le= and publisher deque cap


@pytest.fixture
def client():
    return TestClient(server.app)


def _parse_window_pills(js: str) -> list[tuple[str, int]]:
    """Extract (label, s) pairs from the WINDOW_PILLS array literal."""
    m = re.search(
        r"const\s+WINDOW_PILLS\s*=\s*\[(.*?)\];",
        js,
        re.DOTALL,
    )
    assert m is not None, "WINDOW_PILLS array not found in ambient_chart.js"
    body = m.group(1)
    return [
        (label, int(s))
        for label, s in re.findall(
            r"\{\s*label:\s*'([^']+)'\s*,\s*s:\s*(\d+)\s*\}",
            body,
        )
    ]


def test_window_pills_all_within_server_max_since_s(client):
    """Every chart window pill must be <= 18000 so fetches never 422."""
    r = client.get("/static/ambient_chart.js")
    assert r.status_code == 200
    pills = _parse_window_pills(r.text)
    assert pills, "expected at least one WINDOW_PILLS entry"
    for label, s in pills:
        assert s <= _MAX_SINCE_S, (
            f"WINDOW_PILLS entry {label!r} has s={s} > {_MAX_SINCE_S} "
            f"(server rejects with 422)"
        )


def test_window_pills_have_no_six_hour_option(client):
    """The invalid 6 h / 21600 pill must not appear in the UI."""
    r = client.get("/static/ambient_chart.js")
    assert r.status_code == 200
    pills = _parse_window_pills(r.text)
    labels = [label for label, _ in pills]
    seconds = [s for _, s in pills]
    assert "6 h" not in labels
    assert 21600 not in seconds
    # Max offered window is the honest 5 h cap.
    assert max(seconds) == _MAX_SINCE_S
    assert any(label == "5 h max" and s == _MAX_SINCE_S for label, s in pills)


def test_history_endpoint_still_rejects_six_hours(client):
    """Server contract: since_s=21600 (6 h) remains 422, not clamped."""
    r = client.get("/ambient_noise/history?since_s=21600")
    assert r.status_code == 422
