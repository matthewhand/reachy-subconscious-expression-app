"""voice_mode=haru: a third remote backend beside local and Pipecat (issue #273)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

HARU_LAN = "wss://haru-host.lan/v1/dialogue"


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "vp.json"))
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv("REACHY_WAKEWORD_VOICE_MODES", raising=False)
    for k in (vm.HARU_ENABLE_ENV, vm.HARU_URL_ENV):
        monkeypatch.delenv(k, raising=False)
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    ps.reset_unavailable_notice()
    yield
    vm.clear_session_override()
    vm.clear_voice_path()
    us._cache["key"] = None
    us._cache["data"] = {}


def _enable(monkeypatch, url=HARU_LAN, scope="lan"):
    monkeypatch.setenv(vm.HARU_ENABLE_ENV, "1")
    monkeypatch.setenv(vm.HARU_URL_ENV, url)
    us.set_value("processing_scope", scope)


def test_haru_is_a_mode_and_a_setting_choice():
    assert vm.MODE_HARU == "haru"
    assert vm.MODE_HARU in vm.MODES
    assert "haru" in us.ALLOWED["voice_mode"].choices
    assert vm.DEFAULT_MODE == vm.MODE_LOCAL


def test_haru_session_when_enabled_on_lan(monkeypatch):
    _enable(monkeypatch)
    vm.set_mode("haru")
    s = vm.resolve_session()
    assert s.mode == "haru" and s.path == vm.PATH_HARU and s.fail_closed is False
    assert vm.haru_enabled() is True


def test_haru_fails_closed_when_not_enabled(monkeypatch):
    us.set_value("processing_scope", "lan")
    vm.set_mode("haru")
    s = vm.resolve_session()
    assert s.path == vm.PATH_HARU_UNAVAILABLE
    assert s.fail_closed is True
    assert s.speak is None


def test_haru_blocked_under_device_scope(monkeypatch):
    _enable(monkeypatch, scope="device")
    vm.set_mode("haru")
    assert vm.haru_enabled() is False
    assert vm.resolve_session().path == vm.PATH_HARU_UNAVAILABLE


def test_haru_url_must_be_websocket(monkeypatch):
    _enable(monkeypatch, url="http://haru-host.lan:18117")
    assert vm.haru_enabled() is False


def test_set_voice_mode_tool_offers_haru():
    from reachy_subconscious_expression_app.conscious.conv_settings_tool import SetVoiceModeTool
    enum = SetVoiceModeTool.parameters_schema["properties"]["mode"]["enum"]
    assert "haru" in enum
    out = SetVoiceModeTool().run(mode="haru")
    assert out["ok"] is True and out["voice_mode"] == "haru"


def test_configured_label_names_haru(monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts
    vm.set_mode("haru")
    assert live_contracts.configured_voice_path_label() == "haru (configured)"


def test_wake_word_map_accepts_haru():
    from reachy_subconscious_expression_app.wakewords import pipeline_map as pm
    assert pm.parse_wakeword_voice_modes("okay_nabu:haru") == {"okay_nabu": "haru"}
