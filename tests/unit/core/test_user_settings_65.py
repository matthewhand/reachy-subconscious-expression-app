"""Issue #65 — user-settings file: allow-list, clamp, persistence, safety."""
from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.core import user_settings as us


def test_unknown_key_is_refused_and_credentials_unreachable():
    for bad in ("api_key", "wifi_password", "openai_api_key", "network",
                "base_url", "hf_token", "../etc/passwd"):
        with pytest.raises(us.SettingError):
            us.set_value(bad, "x")
    assert us.all_settings() == {}


def test_allow_list_has_no_secret_or_network_keys():
    banned = ("key", "token", "secret", "password", "url", "host", "wifi",
              "network", "ssid", "provider", "endpoint")
    for k in us.ALLOWED:
        assert not any(b in k for b in banned), k


@pytest.mark.parametrize("key,val,expect", [
    ("statue_rest_s", 1, 5.0),
    ("statue_rest_s", 999999, 3600.0),
    ("statue_rest_s", "45", 45.0),
    ("idle_sleep_s", 5, 60.0),
    ("idle_sleep_s", 10 ** 9, 86400.0),
    ("noise_wake_return_s", 10, 15.0),
    ("noise_wake_return_s", 9999, 600.0),
    ("noise_wake_return_s", 90, 90.0),
    ("no_person_aggressive_s", 5, 15.0),
    ("no_person_aggressive_s", 9999, 1800.0),
    ("no_person_aggressive_s", 90, 90.0),
    ("volume_pct", 0, 5),
    ("volume_pct", 250, 100),
    ("volume_pct", 61.6, 62),
    ("noise_wake_enabled", "off", False),
    ("noise_wake_enabled", "Yes", True),
    ("noise_wake_sensitivity", "HIGH", "high"),
    ("wave_idle_interval_s", 0.1, 0.5),
    ("wave_idle_interval_s", 99, 5.0),
    ("wave_diff_thresh", 0.0, 0.005),
    ("wave_diff_thresh", 9, 0.25),
    ("pose_imgsz", 64, 128),
    ("pose_imgsz", 999, 640),
    ("torch_threads", 0, 1),
    ("torch_threads", 16, 4),
    ("statue_peek_yaw_deg", 90, 40.0),
    ("statue_peek_pitch_deg", -90, -40.0),
    ("statue_peek_roll_deg", 12, 12.0),
    ("statue_peek_ease_s", 0.01, 0.3),
    ("statue_peek_hold_s", 9, 1.0),
    ("wave_settle_s", -1, 0.0),
    ("wave_settle_s", 99, 15.0),
    ("wave_reseed_s", 0.5, 2.0),
    ("wave_reseed_s", 999, 60.0),
    ("track_fine_band_deg", 0.5, 2.0),
    ("track_fine_band_deg", 90, 30.0),
    ("track_torso_share", 0.0, 0.3),
    ("track_torso_share", 2, 1.0),
    ("track_torso_speed_deg", 0.5, 2.0),
    ("track_torso_speed_deg", 90, 30.0),
    ("track_head_recenter_deg", 0.1, 1.0),
    ("track_head_recenter_deg", 90, 25.0),
    ("wake_words", "okay_nabu, alexa", "okay_nabu,alexa"),
    ("processing_scope", "DEVICE", "device"),
    ("processing_scope", "lan", "lan"),
    ("processing_scope", "cloud", "cloud"),
    ("think_cue_device", "OFF", "off"),
    ("think_cue_lan", "Motion", "motion"),
    ("think_cue_cloud", "motion+sound", "motion+sound"),
    ("voice_mode", "LOCAL", "local"),
    ("voice_mode", "pipecat_fast", "pipecat_fast"),
    ("voice_mode", "diarize", "diarize"),
])
def test_values_are_clamped_and_persisted(key, val, expect):
    assert us.set_value(key, val) == expect
    assert us.get(key) == expect
    assert json.loads(us.settings_file().read_text())[key] == expect


@pytest.mark.parametrize("key,val", [
    ("statue_rest_s", "soon"), ("statue_rest_s", float("nan")),
    ("noise_wake_enabled", "maybe"), ("noise_wake_sensitivity", "ultra"),
    ("wake_words", ""), ("wake_words", "!!!"),
    ("processing_scope", "orbit"),
    ("think_cue_lan", "wiggle"),
    ("voice_mode", "whisper"),
])
def test_bad_values_raise_and_do_not_write(key, val):
    with pytest.raises(us.SettingError):
        us.set_value(key, val)
    assert not us.settings_file().exists()


def test_corrupt_or_hand_edited_file_is_sanitised_on_read():
    us.settings_file().write_text(json.dumps(
        {"statue_rest_s": -50, "volume_pct": "loud", "hf_token": "abc",
         "noise_wake_enabled": True}))
    assert us.all_settings() == {"statue_rest_s": 5.0,
                                 "noise_wake_enabled": True}
    us.settings_file().write_text("{not json")
    assert us.all_settings() == {}


def test_clear_restores_default():
    us.set_value("statue_rest_s", 60)
    assert us.clear("statue_rest_s") is True
    assert us.get("statue_rest_s", 30.0) == 30.0
    assert us.clear("statue_rest_s") is False


def test_file_lives_under_isolated_state_not_real_home(tmp_path):
    assert str(us.settings_file()).startswith(str(tmp_path))
