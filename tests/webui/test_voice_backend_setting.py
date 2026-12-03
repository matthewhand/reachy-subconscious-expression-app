"""Settings > Audio & voice: one card picks the voice backend (issue #273)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import haru_config as hcfg
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.webui import settings_registry as sr


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "vp.json"))
    monkeypatch.setenv(hcfg.FILE_ENV, str(tmp_path / "haru.json"))
    monkeypatch.delenv("REACHY_WAKEWORD_VOICE_MODES", raising=False)
    us._cache["key"] = None
    us._cache["data"] = {}
    hcfg.reset_cache_for_tests()
    vm.clear_session_override()
    yield
    us._cache["key"] = None
    us._cache["data"] = {}
    hcfg.reset_cache_for_tests()
    vm.clear_session_override()


def _setting():
    return next(s for s in sr.REGISTRY if s.key == "voice_backend")


def test_card_lists_all_backends_in_audio_section():
    s = _setting()
    assert s.section == "audio"
    mode = next(f for f in s.fields if f.name == "mode")
    assert mode.type == "radio"
    assert mode.options == ["local", "auto", "pipecat_fast", "diarize", "haru"]


def test_haru_fields_only_enabled_for_haru_and_tools_greyed_with_reason():
    s = _setting()
    by = {f.name: f for f in s.fields}
    for name in ("haru_persona", "haru_name", "haru_language", "haru_backchannel",
                 "haru_eop_bias", "haru_guidance_scale", "haru_temperature"):
        assert by[name].enabled_when == {"mode": "haru"}, name
    assert by["haru_persona"].type == "text"
    assert by["haru_tools"].disabled_reason
    view = s.view()
    assert view["value"]["mode"] == "local"
    assert view["value"]["haru_language"] == "en"


def test_put_sets_mode_and_haru_card():
    s = _setting()
    ok, err = s.apply({"mode": "haru", "haru_persona": "A small robot.",
                       "haru_backchannel": "mid", "haru_eop_bias": -1})
    assert ok, err
    assert us.get("voice_mode") == "haru"
    cfg = hcfg.load()
    assert cfg["persona"] == "A small robot." and cfg["backchannel"] == "mid"
    assert cfg["eop_bias"] == -1.0


def test_put_rejects_bad_haru_values_without_changing_mode():
    s = _setting()
    ok, err = s.apply({"mode": "haru", "haru_guidance_scale": 9})
    assert not ok and err
    assert us.get("voice_mode") in (None, "local")


def test_disabled_tools_field_cannot_be_turned_on():
    s = _setting()
    ok, _ = s.apply({"mode": "haru", "haru_tools": True})
    assert ok
    assert s.view()["value"]["haru_tools"] is False


def test_auto_setting_shows_server_selected_pipeline(monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts

    setting = _setting()
    assert setting.apply({"mode": "auto"}) == (True, "")
    catalog = {"active": "second", "pipelines": [
        {"id": "first", "stt": "stt-1", "llm": "llm-1", "tts": "tts-1"},
        {"id": "second", "stt": "stt-2", "llm": "llm-2", "tts": "tts-2"},
    ]}
    monkeypatch.setattr(live_contracts, "read_voice_path",
                        lambda: {"voice_path": "pipecat", "pipeline_catalog": catalog})
    response = setting.view()["value"]
    assert response["mode"] == "auto"
    assert response["pipeline_catalog"] == catalog


def test_auto_reports_only_known_diagnostic_codes(monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts

    setting = _setting()
    assert setting.apply({"mode": "auto"}) == (True, "")
    snapshot = {"voice_path": "pipecat_unavailable", "pipeline_error": "media",
                "reason": "private exception detail"}
    monkeypatch.setattr(live_contracts, "read_voice_path", lambda: snapshot)
    assert "WebRTC audio" in setting.view()["value"]["pipeline_error"]
    snapshot["pipeline_error"] = "private exception detail"
    assert setting.view()["value"]["pipeline_error"] is None
    assert "private exception detail" not in str(setting.view())
