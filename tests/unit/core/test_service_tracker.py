"""Unit tests for ServiceTracker: attempt tracking, relative time, and health probing."""

from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reachy_subconscious_expression_app.behaviours import power as power_mod
from reachy_subconscious_expression_app.core.service_tracker import (
    ServiceStatus,
    ServiceTracker,
)


@pytest.fixture
def configured_env(monkeypatch):
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "http://tts.example:18080/v1")
    monkeypatch.setenv("LOCAL_STT_URL", "http://stt.example:9002/v1")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://llm.example:8000/v1")
    monkeypatch.setenv("VISION_LLM_URL", "http://vision.example:8000/v1")
    monkeypatch.setenv("HA_URL", "http://ha.example:8123")
    monkeypatch.setenv("HERMES_CORE_URL", "http://hermes.example:8642")
    monkeypatch.setenv("HERMES_SECONDARY_URL", "http://hermes-sec.example:8642")
    monkeypatch.setenv("REACHY_AUDIOHUB_URL", "http://audiohub.example:18080/v1")


@pytest.fixture
def tracker(configured_env):
    t = ServiceTracker.get()
    t.reset_status()
    return t


def test_service_status_update_time_since():
    s = ServiceStatus(id='test', name='Test', category='test', endpoint='http://test', details='details')
    s.update_time_since()
    assert s.time_since == 'never'

    now = time.time()
    s.last_attempt_ts = now - 2
    s.update_time_since(now)
    assert s.time_since == 'just now'

    s.last_attempt_ts = now - 35
    s.update_time_since(now)
    assert s.time_since == '35s ago'

    s.last_attempt_ts = now - 180
    s.update_time_since(now)
    assert s.time_since == '3m ago'

    s.last_attempt_ts = now - 7200
    s.update_time_since(now)
    assert s.time_since == '2h ago'


def test_unconfigured_lists_only_daemon(monkeypatch):
    for name in (
        "REACHY_TTS_NETWORK_URL", "LOCAL_TTS_URL", "LOCAL_STT_URL",
        "LOCAL_STT_PRIMARY", "OPENAI_BASE_URL", "LOCAL_LLM_URL",
        "REACHY_LAN_BASE_URL", "REACHY_LAN_PROXY_URL", "REACHY_LAN_LLM_URL",
        "VISION_LLM_URL", "HA_URL", "HERMES_CORE_URL", "HERMES_URL",
        "HERMES_SECONDARY_URL", "REACHY_AUDIOHUB_URL",
    ):
        monkeypatch.delenv(name, raising=False)
    t = ServiceTracker.get()
    t.reset_status()
    ids = {s.id for s in t.get_all()}
    assert ids == {"reachy_daemon"}


def test_default_services_registered(tracker):
    services = tracker.get_all()
    assert len(services) >= 9
    ids = {s.id for s in services}
    assert 'network_tts' in ids
    assert 'local_stt' in ids
    assert 'litellm_proxy' in ids
    assert 'reachy_daemon' in ids

    for s in services:
        assert s.status == 'not_tried'
        assert s.time_since == 'never'
        assert s.last_attempt_ts is None


def test_record_attempt_success(tracker):
    tracker.record_attempt(
        'network_tts',
        success=True,
        latency_ms=150,
        http_code=200,
    )
    svc = tracker.get_service('network_tts')
    assert svc is not None
    assert svc.status == 'successful'
    assert svc.latency_ms == 150
    assert svc.http_code == 200
    assert svc.error is None
    assert svc.last_attempt_ts is not None
    assert svc.time_since == 'just now'


def test_record_attempt_failure(tracker):
    tracker.record_attempt(
        'litellm_proxy',
        success=False,
        latency_ms=2500,
        error='ConnectError: connection refused',
    )
    svc = tracker.get_service('litellm_proxy')
    assert svc is not None
    assert svc.status == 'failed'
    assert svc.latency_ms == 2500
    assert 'connection refused' in svc.error
    assert svc.http_code is None


def test_get_summary_counts(tracker):
    tracker.record_attempt('network_tts', True, latency_ms=100, http_code=200)
    tracker.record_attempt('local_stt', False, error='Timeout')
    summary = tracker.get_summary()

    assert summary['total'] >= 9
    assert summary['successful'] == 1
    assert summary['failed'] == 1
    assert summary['not_tried'] == summary['total'] - 2
    assert 'power' in summary
    assert isinstance(summary['is_battery'], bool)


def test_get_summary_detects_battery(tracker, monkeypatch):
    class FakeDetector:
        def detect(self):
            return power_mod.PowerSource.BATTERY

    monkeypatch.setattr(power_mod, 'default_detector', lambda: FakeDetector())
    summary = tracker.get_summary()
    assert summary['is_battery'] is True
    assert summary['power']['source'] == 'battery'
    assert summary['power']['profile']['antenna_listening'] is False


@pytest.mark.asyncio
async def test_probe_local_stt_sends_lan_stt_headers(tracker, monkeypatch):
    monkeypatch.setenv("LOCAL_STT_KEY", "lan-stt-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-must-not-leave")
    seen = []
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client

    async def _get(url, headers=None):
        seen.append(dict(headers or {}))
        return mock_resp

    mock_client.get.side_effect = _get
    with patch("httpx.AsyncClient", return_value=mock_client):
        res = await tracker.probe("local_stt")
    assert res.status == "successful"
    assert seen
    assert seen[0].get("Authorization") == "Bearer lan-stt-token"
    assert "sk-must-not-leave" not in str(seen)


@pytest.mark.asyncio
async def test_probe_vision_cloud_url_blocked_under_lan(tracker, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("VISION_LLM_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("VISION_LLM_MODEL", "gpt-4o-mini")
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("lan")
    tracker.reload_definitions()
    seen = []

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client

    async def _get(*a, **k):
        seen.append(a)
        raise AssertionError("lan scope must not probe a cloud vision URL")

    mock_client.get.side_effect = _get
    with patch("httpx.AsyncClient", return_value=mock_client):
        res = await tracker.probe("vision_llm")
    assert seen == []
    assert res.status == "failed"
    assert "scope" in (res.error or "").lower()
    us._cache["key"] = None
    us._cache["data"] = {}


@pytest.mark.asyncio
async def test_probe_http_service_success(tracker):
    mock_resp = MagicMock()
    mock_resp.status_code = 200

    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.return_value = mock_resp

    with patch('httpx.AsyncClient', return_value=mock_client):
        res = await tracker.probe('network_tts')
        assert res.status == 'successful'
        assert res.http_code == 200
        assert res.error is None


@pytest.mark.asyncio
async def test_probe_http_service_failure(tracker):
    mock_client = AsyncMock()
    mock_client.__aenter__.return_value = mock_client
    mock_client.get.side_effect = Exception('Connection dropped')

    with patch('httpx.AsyncClient', return_value=mock_client):
        res = await tracker.probe('network_tts')
        assert res.status == 'failed'
        assert 'Connection dropped' in res.error


@pytest.mark.asyncio
async def test_probe_systemd_daemon(tracker):
    # Production calls check_output(..., text=True), so the return is str
    # (then .strip() / == "active"). A bytes mock would make out == "active"
    # fail even when systemctl reported active.
    with patch(
        "reachy_subconscious_expression_app.core.service_tracker.subprocess.check_output",
        return_value="active\n",
    ):
        res = await tracker.probe('reachy_daemon')
        assert res.status == 'successful'


@pytest.mark.asyncio
async def test_probe_all(tracker):
    with patch.object(tracker, 'probe', new_callable=AsyncMock) as mock_probe:
        def side_effect(sid):
            s = tracker.get_service(sid)
            s.status = 'successful'
            return s
        mock_probe.side_effect = side_effect

        results = await tracker.probe_all()
        assert len(results) >= 9
        assert mock_probe.call_count == len(results)
