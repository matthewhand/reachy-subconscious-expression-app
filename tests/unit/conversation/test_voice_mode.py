"""voice_mode resolver — local default, two distinct paths, fail-visible diarize."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


PIPECAT_LAN = "http://pipecat-host.lan:8186"
PIPECAT_CLOUD = "https://pipecat.example.com"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv(vm.ENABLE_ENV, raising=False)
    monkeypatch.delenv(vm.URL_ENV, raising=False)
    monkeypatch.delenv(vm.TRANSPORT_ENV, raising=False)
    monkeypatch.delenv(vm.DIARIZER_ENV, raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_LAN_ONLY", raising=False)
    monkeypatch.delenv("REACHY_PIPECAT_ALLOW_CLOUD", raising=False)
    monkeypatch.delenv(vm.FALLBACK_ENV, raising=False)
    monkeypatch.delenv("REACHY_WAKEWORD_VOICE_MODES", raising=False)
    monkeypatch.delenv("REACHY_DIARIZE_DISCOVERY_URL", raising=False)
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


def test_default_is_local_and_does_not_touch_pipecat():
    assert vm.current() == vm.MODE_LOCAL
    session = vm.resolve_session()
    assert session.mode == vm.MODE_LOCAL
    assert session.path == "local"
    assert session.fail_closed is False
    assert session.speak is None
    assert vm.pipecat_enabled() is False


def test_set_mode_persists_enum_only():
    assert vm.set_mode("pipecat_fast") == vm.MODE_PIPECAT
    assert us.get(vm.SETTING_KEY) == vm.MODE_PIPECAT
    assert vm.current() == vm.MODE_PIPECAT
    with pytest.raises(us.SettingError):
        vm.set_mode("whisper")
    assert vm.current() == vm.MODE_PIPECAT


def test_pipecat_off_without_enable_even_if_url_set(monkeypatch):
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    ps.set_scope("lan")
    assert vm.pipecat_enabled() is False
    session = vm.resolve_session()
    assert session.mode == vm.MODE_LOCAL


def test_pipecat_fallback_default_is_none():
    assert vm.pipecat_fallback() == vm.FALLBACK_NONE


def test_pipecat_fallback_unset_and_unknown_are_none(monkeypatch):
    assert vm.pipecat_fallback() == vm.FALLBACK_NONE
    monkeypatch.setenv(vm.FALLBACK_ENV, "silent")
    assert vm.pipecat_fallback() == vm.FALLBACK_NONE
    monkeypatch.setenv(vm.FALLBACK_ENV, "LOCAL")
    assert vm.pipecat_fallback() == vm.FALLBACK_LOCAL


def test_pipecat_fast_fails_closed_when_not_configured(monkeypatch, caplog):
    vm.set_mode(vm.MODE_PIPECAT)
    with caplog.at_level("ERROR"):
        session = vm.resolve_session()
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.fail_closed is True
    assert session.speak is None
    assert "unavailable" in caplog.text.lower()
    assert vm.voice_path() == vm.PATH_PIPECAT_UNAVAILABLE


def test_pipecat_fast_fallback_local_when_explicitly_set(monkeypatch):
    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    vm.set_mode(vm.MODE_PIPECAT)
    session = vm.resolve_session()
    assert session.path == "local"
    assert session.fail_closed is False
    assert session.speak == vm.PIPECAT_FALLBACK_LINE


def test_pipecat_fast_blocked_under_lan_without_lan_only(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    ps.set_scope("lan")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is False
    session = vm.resolve_session()
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.fail_closed is True
    assert session.speak is None


def test_pipecat_fast_blocked_under_device_without_lan_only(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    ps.set_scope("device")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is False
    session = vm.resolve_session()
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.speak is None


def test_pipecat_fast_uses_smallwebrtc_when_lan_only(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is True
    assert vm.pipecat_transport_name() == vm.TRANSPORT_SMALLWEBRTC
    session = vm.resolve_session()
    assert session.path == "pipecat"
    assert session.fail_closed is False
    assert session.speak is None


def test_pipecat_fast_allowed_under_cloud_without_lan_only(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    ps.set_scope("cloud")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is True
    session = vm.resolve_session()
    assert session.path == "pipecat"
    assert session.speak is None


def test_pipecat_fast_allowed_under_lan_with_allow_cloud(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    ps.set_scope("lan")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is True
    session = vm.resolve_session()
    assert session.path == "pipecat"
    assert session.speak is None


def test_pipecat_allow_cloud_does_not_open_device_scope(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    ps.set_scope("device")
    vm.set_mode(vm.MODE_PIPECAT)
    assert vm.pipecat_enabled() is False
    session = vm.resolve_session()
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.speak is None


def test_pipecat_fast_blocked_under_device_uses_local_when_fallback_set(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_ALLOW_CLOUD", "1")
    monkeypatch.setenv(vm.FALLBACK_ENV, "local")
    ps.set_scope("device")
    vm.set_mode(vm.MODE_PIPECAT)
    session = vm.resolve_session()
    assert session.path == "local"
    assert session.speak == vm.PIPECAT_FALLBACK_LINE


def test_pipecat_lan_scope_refuses_cloud_url(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_CLOUD)
    ps.set_scope("lan")
    assert vm.pipecat_enabled() is False
    vm.set_mode(vm.MODE_PIPECAT)
    session = vm.resolve_session()
    assert session.path == vm.PATH_PIPECAT_UNAVAILABLE
    assert session.speak is None


def test_pipecat_device_scope_refuses_lan_url(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    ps.set_scope("device")
    assert vm.pipecat_enabled() is False


def test_websocket_transport_is_not_the_pipecat_default(monkeypatch):
    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    assert vm.pipecat_transport_name() == vm.TRANSPORT_SMALLWEBRTC
    monkeypatch.setenv(vm.TRANSPORT_ENV, "smallwebrtc")
    assert vm.pipecat_transport_name() == vm.TRANSPORT_SMALLWEBRTC
    monkeypatch.setenv(vm.TRANSPORT_ENV, "websocket_protobuf")
    assert vm.pipecat_transport_name() == vm.TRANSPORT_WEBSOCKET


def test_unrecognised_mode_falls_back_to_local_not_blocked(monkeypatch):
    monkeypatch.setattr(vm, "current", lambda **k: "whisper")
    session = vm.resolve_session()
    assert session.path == "local"
    assert session.fail_closed is False
    assert session.speak is None


def test_diarize_mode_fails_closed_when_backend_down():
    vm.set_mode(vm.MODE_DIARIZE)
    session = vm.resolve_session(diarizer_available=False)
    assert session.path == "blocked"
    assert session.fail_closed is True
    assert session.speak == vm.DIARIZE_UNAVAILABLE_LINE


def test_diarize_mode_does_not_fall_back_to_local_or_pipecat():
    vm.set_mode(vm.MODE_DIARIZE)
    session = vm.resolve_session(diarizer_available=False)
    assert session.path != "local"
    assert session.path != "pipecat"


def test_diarize_mode_uses_configured_backend_when_up():
    vm.set_mode(vm.MODE_DIARIZE)
    session = vm.resolve_session(diarizer_available=True, diarizer_name="moss")
    assert session.path == "diarize"
    assert session.fail_closed is False
    assert session.diarizer == "moss"


def test_diarizer_env_default_is_moss(monkeypatch):
    assert vm.configured_diarizer() == "moss"
    monkeypatch.setenv(vm.DIARIZER_ENV, "nemo")
    assert vm.configured_diarizer() == "nemo"
    monkeypatch.setenv(vm.DIARIZER_ENV, "whisper")
    assert vm.configured_diarizer() == "moss"


def test_saved_profile_pipecat_consumed_at_resolve(monkeypatch):
    """An explicit saved wake pipecat pipeline selects Pipecat at resolve time (#282)."""
    from reachy_subconscious_expression_app.core import voice_profile as vp

    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")
    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="pipecat"))

    session = vm.resolve_session_with_saved_profile(wake_id="okay_nabu")
    assert session.mode == vm.MODE_PIPECAT
    assert session.path == "pipecat"
    assert session.fail_closed is False


def test_saved_profile_local_is_noop(monkeypatch):
    """A saved local pipeline leaves the default local session unchanged (#282)."""
    from reachy_subconscious_expression_app.core import voice_profile as vp

    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="local"))

    session = vm.resolve_session_with_saved_profile(wake_id="okay_nabu")
    assert session.mode == vm.MODE_LOCAL
    assert session.path == "local"


def test_session_override_wins_over_saved_profile(monkeypatch):
    """An explicit set_voice_mode override is not replaced by a saved profile (#282)."""
    from reachy_subconscious_expression_app.core import voice_profile as vp

    monkeypatch.setenv(vm.ENABLE_ENV, "1")
    monkeypatch.setenv(vm.URL_ENV, PIPECAT_LAN)
    monkeypatch.setenv("REACHY_PIPECAT_LAN_ONLY", "1")
    ps.set_scope("lan")
    vp.clear_options_cache()
    vp._store_cache = None
    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="pipecat"))

    vm.set_mode(vm.MODE_LOCAL)
    session = vm.resolve_session_with_saved_profile(wake_id="okay_nabu")
    assert session.mode == vm.MODE_LOCAL
    assert session.path == "local"
