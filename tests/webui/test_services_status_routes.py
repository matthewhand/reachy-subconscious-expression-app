"""Unit and integration tests for /status, /services, and /api/status endpoints."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core.service_tracker import (
    ServiceStatus,
    ServiceTracker,
)
from reachy_subconscious_expression_app.webui import server


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def reset_tracker():
    tracker = ServiceTracker.get()
    tracker.reset_status()
    yield tracker


def test_get_status_html(client):
    r = client.get('/status')
    assert r.status_code == 200
    assert 'Connected Services' in r.text
    assert 'Status' in r.text
    assert 'battery' in r.text.lower() or 'ac' in r.text.lower()


def test_get_services_html_alias(client):
    r = client.get('/services')
    assert r.status_code == 200
    assert 'Connected Services' in r.text


def test_get_api_status_json(client):
    r = client.get('/api/status')
    assert r.status_code == 200
    data = r.json()
    assert 'total' in data
    assert 'successful' in data
    assert 'failed' in data
    assert 'not_tried' in data
    assert 'power' in data
    assert 'services' in data
    assert isinstance(data['services'], list)
    assert len(data['services']) >= 1
    assert any(s.get("id") == "reachy_daemon" for s in data["services"])


def test_post_api_status_probe_all(client):
    mock_summary = {
        'total': 9,
        'successful': 9,
        'failed': 0,
        'not_tried': 0,
        'power': {'source': 'ac', 'profile': {}},
        'is_battery': False,
        'ts': 123456.0,
        'services': [],
    }
    with patch.object(ServiceTracker.get(), 'probe_all', new_callable=AsyncMock) as mock_probe_all:
        with patch.object(ServiceTracker.get(), 'get_summary', return_value=mock_summary):
            r = client.post('/api/status/probe')
            assert r.status_code == 200
            data = r.json()
            assert data['successful'] == 9
            assert mock_probe_all.called


def test_post_api_status_probe_single_service(client):
    dummy_status = ServiceStatus(
        id='network_tts',
        name='Network TTS (Breeze)',
        category='tts',
        endpoint='http://tts.example:18080/v1',
        details='Model: breeze',
        status='successful',
        latency_ms=120,
        http_code=200,
    )
    with patch.object(ServiceTracker.get(), 'probe', new_callable=AsyncMock, return_value=dummy_status):
        r = client.post('/api/status/probe/network_tts')
        assert r.status_code == 200
        data = r.json()
        assert data['ok'] is True
        assert data['service']['id'] == 'network_tts'
        assert data['service']['status'] == 'successful'
        assert data['service']['latency_ms'] == 120


def test_post_api_status_probe_unknown_service(client):
    r = client.post('/api/status/probe/nonexistent_service_xyz')
    assert r.status_code == 404
    assert r.json()['ok'] is False
    assert 'Unknown service' in r.json()['error']
