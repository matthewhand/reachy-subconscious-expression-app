"""processing_scope gates outside the chat turn: network TTS, piper fetch, notice."""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.tts import engines


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()


@pytest.mark.parametrize("scope,url,ok", [
    ("cloud", "https://tts.example.com/v1", True),
    ("cloud", "http://tts-hub.local:8080/v1", True),
    ("lan", "http://tts-hub.local:8080/v1", True),
    ("lan", "https://tts.example.com/v1", False),
    ("device", "http://tts-hub.local:8080/v1", False),
    ("device", "https://tts.example.com/v1", False),
])
def test_network_tts_follows_scope(monkeypatch, scope, url, ok):
    monkeypatch.setattr(engines, "resolve_network_env", lambda name: url)
    ps.set_scope(scope)
    assert engines.NetworkTTSEngine().is_available() is ok
    assert engines.network_configured() is ok


def test_network_tts_unset_url_is_unavailable(monkeypatch):
    monkeypatch.setattr(engines, "resolve_network_env", lambda name: "")
    assert engines.NetworkTTSEngine().is_available() is False


@pytest.mark.parametrize("scope,local_only", [
    ("cloud", False), ("lan", True), ("device", True),
])
def test_piper_voice_fetch_is_cache_only_outside_cloud(monkeypatch, scope, local_only):
    calls: list[dict] = []

    def fake_download(**kw):
        calls.append(kw)
        raise FileNotFoundError("not cached")

    hf_mod = types.ModuleType("huggingface_hub")
    hf_mod.hf_hub_download = fake_download
    piper_mod = types.ModuleType("piper")
    piper_mod.PiperVoice = object
    monkeypatch.setitem(sys.modules, "huggingface_hub", hf_mod)
    monkeypatch.setitem(sys.modules, "piper", piper_mod)
    ps.set_scope(scope)
    eng = engines.PiperEngine()
    eng._voice_cache = {}
    assert eng._load_voice("en_US-lessac-low") is None
    assert calls and all(c.get("local_files_only", False) is local_only for c in calls)


def test_set_scope_rearms_unavailable_notice():
    ps.set_scope("device")
    assert ps.consume_unavailable_line("chat_llm") == ps.DEVICE_CHAT_LINE
    assert ps.consume_unavailable_line("chat_llm") is None
    ps.set_scope("cloud")
    ps.set_scope("device")
    assert ps.consume_unavailable_line("chat_llm") == ps.DEVICE_CHAT_LINE
