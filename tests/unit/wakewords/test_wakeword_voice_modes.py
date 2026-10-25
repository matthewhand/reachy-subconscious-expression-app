"""Per-wake-word voice_mode from REACHY_WAKEWORD_VOICE_MODES (default empty)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.wakewords import pipeline_map as pm


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delenv(pm.WAKEWORD_VOICE_MODES_ENV, raising=False)
    monkeypatch.delenv(vm.ENABLE_ENV, raising=False)
    monkeypatch.delenv(vm.URL_ENV, raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    monkeypatch.delenv(vm.FALLBACK_ENV, raising=False)
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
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


def test_empty_env_is_no_per_wake_override():
    assert pm.wakeword_voice_modes() == {}
    assert pm.voice_mode_for("okay_nabu") is None
    assert vm.current(wake_id="okay_nabu") == vm.MODE_LOCAL


def test_parses_okay_nabu_pipecat_fast(monkeypatch):
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:pipecat_fast")
    assert pm.voice_mode_for("okay_nabu") == vm.MODE_PIPECAT
    assert pm.voice_mode_for("alexa") is None
    assert vm.current(wake_id="okay_nabu") == vm.MODE_PIPECAT
    assert vm.current(wake_id="alexa") == vm.MODE_LOCAL


def test_falls_back_to_global_user_setting(monkeypatch):
    us.set_value(vm.SETTING_KEY, vm.MODE_DIARIZE)
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:pipecat_fast")
    assert vm.current(wake_id="alexa") == vm.MODE_DIARIZE
    assert vm.current(wake_id="okay_nabu") == vm.MODE_PIPECAT


def test_set_voice_mode_overrides_wake_map_for_session(monkeypatch):
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:pipecat_fast")
    assert vm.current(wake_id="okay_nabu") == vm.MODE_PIPECAT
    vm.set_mode(vm.MODE_LOCAL)
    assert vm.current(wake_id="okay_nabu") == vm.MODE_LOCAL
    vm.clear_session_override()
    assert vm.current(wake_id="okay_nabu") == vm.MODE_PIPECAT


def test_unknown_mode_in_map_is_ignored(monkeypatch):
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:whisper,alexa:diarize")
    assert pm.voice_mode_for("okay_nabu") is None
    assert pm.voice_mode_for("alexa") == vm.MODE_DIARIZE


def test_wake_pipecat_unavailable_fails_closed_by_default(monkeypatch):
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:pipecat_fast")
    ps.set_scope("lan")
    session = vm.resolve_session(wake_id="okay_nabu")
    assert session.mode == vm.MODE_PIPECAT
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.fail_closed is True
    assert session.speak is None
    assert vm.voice_path() == vm.PATH_PIPECAT_UNAVAILABLE


def test_wake_pipecat_unavailable_uses_local_when_fallback_set(monkeypatch):
    monkeypatch.setenv(pm.WAKEWORD_VOICE_MODES_ENV, "okay_nabu:pipecat_fast")
    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    ps.set_scope("lan")
    session = vm.resolve_session(wake_id="okay_nabu")
    assert session.mode == vm.MODE_PIPECAT
    assert session.path == "local"
    assert session.fail_closed is False
    assert session.speak == vm.PIPECAT_FALLBACK_LINE
