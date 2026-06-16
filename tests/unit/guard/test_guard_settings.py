"""Guard operator settings — pan interval, expression pool/order, stand-up
pose, gallery rotation. Persistent JSON, per-key env override, validation."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.guard import settings as gs


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(gs, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    for k in (
        "REACHY_GUARD_PAN_INTERVAL_S",
        "REACHY_GUARD_PAN_ANGLE_DEG",
        "REACHY_GUARD_EXPRESS_ON_DETECTION",
        "REACHY_GUARD_EXPRESS_ORDER",
        "REACHY_GUARD_STAND_UP_STRAIGHT",
        "REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED",
        "REACHY_GUARD_RECENT_COUNT",
        "REACHY_GUARD_PANORAMA_MODE",
    ):
        monkeypatch.delenv(k, raising=False)


def test_defaults_when_missing():
    assert gs.pan_interval_s() == 60.0
    assert gs.pan_angle_deg() == 34.0
    assert gs.express_on_detection() is True
    assert gs.express_emotions() == list(gs.ALERT_EMOTION_CHOICES)
    assert gs.express_order() == "random"
    assert gs.stand_up_straight() is True
    assert gs.neutral_head_up() == gs.NEUTRAL_HEAD_UP_DEFAULT
    assert gs.neutral_antenna_angle() == gs.NEUTRAL_ANTENNA_ANGLE_DEFAULT
    assert gs.gallery_rotate_unidentified() is True


def test_snapshot_defaults():
    snap = gs.settings()
    assert snap["pan_interval_s"] == 60.0
    assert snap["express_order"] == "random"
    assert snap["express_emotions"] == list(gs.ALERT_EMOTION_CHOICES)
    assert snap["gallery_rotate_unidentified"] is True


def test_pan_interval_roundtrip_and_validation():
    assert gs.set_settings(pan_interval_s=5)[0] is True
    assert gs.pan_interval_s() == 5.0
    assert gs.set_settings(pan_interval_s=-1)[0] is False
    assert gs.set_settings(pan_interval_s=gs.PAN_INTERVAL_MAX_S + 1)[0] is False
    assert gs.set_settings(pan_interval_s="nope")[0] is False  # type: ignore[arg-type]


def test_pan_angle_roundtrip_and_validation():
    assert gs.set_settings(pan_angle_deg=45)[0] is True
    assert gs.pan_angle_deg() == 45.0
    assert gs.set_settings(pan_angle_deg=0)[0] is False          # below min
    assert gs.set_settings(pan_angle_deg=120)[0] is False        # above max
    assert gs.set_settings(pan_angle_deg="x")[0] is False        # type: ignore[arg-type]


def test_express_emotions_subset_and_validation():
    pick = list(gs.ALERT_EMOTION_CHOICES[:2])
    ok, _ = gs.set_settings(express_emotions=pick)
    assert ok is True
    assert gs.express_emotions() == pick
    # Unknown emotion rejected.
    assert gs.set_settings(express_emotions=["not_an_emotion"])[0] is False
    # Non-list rejected.
    assert gs.set_settings(express_emotions="x")[0] is False  # type: ignore[arg-type]


def test_express_emotions_empty_falls_back_to_all():
    # An empty (or all-invalid) stored list must not silently disable the
    # flourish while the toggle is still on — getter falls back to all choices.
    gs.GUARD_SETTINGS_FILE.write_text('{"express_emotions": []}')
    assert gs.express_emotions() == list(gs.ALERT_EMOTION_CHOICES)


def test_express_order_validation():
    assert gs.set_settings(express_order="sequential")[0] is True
    assert gs.express_order() == "sequential"
    assert gs.set_settings(express_order="banana")[0] is False


def test_neutral_pose_roundtrip_and_bounds():
    ok, _ = gs.set_settings(neutral_head_up=10, neutral_antenna_angle=0.3)
    assert ok is True
    assert gs.neutral_head_up() == 10.0       # degrees of pitch
    assert gs.neutral_antenna_angle() == 0.3
    assert gs.set_settings(neutral_head_up=-5)[0] is True    # negative = pitch down
    assert gs.set_settings(neutral_head_up=99)[0] is False   # out of ±30 range
    assert gs.set_settings(neutral_head_up=-99)[0] is False
    assert gs.set_settings(neutral_antenna_angle=99)[0] is False


def test_neutral_pose_defaults_match_sdk_init():
    assert gs.neutral_head_up() == 0.0        # level (cures the dip)
    assert gs.neutral_antenna_angle() == 0.1745  # ±10° splay (SDK INIT antennas)


def test_partial_update_merges():
    gs.set_settings(pan_interval_s=30.0)
    gs.set_settings(express_on_detection=False)
    assert gs.pan_interval_s() == 30.0
    assert gs.express_on_detection() is False
    assert gs.stand_up_straight() is True  # untouched -> default


def test_env_override_wins(monkeypatch):
    gs.set_settings(pan_interval_s=10.0, express_on_detection=True,
                    express_order="random", gallery_rotate_unidentified=True)
    monkeypatch.setenv("REACHY_GUARD_PAN_INTERVAL_S", "99")
    monkeypatch.setenv("REACHY_GUARD_EXPRESS_ON_DETECTION", "off")
    monkeypatch.setenv("REACHY_GUARD_EXPRESS_ORDER", "sequential")
    monkeypatch.setenv("REACHY_GUARD_STAND_UP_STRAIGHT", "0")
    monkeypatch.setenv("REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED", "no")
    assert gs.pan_interval_s() == 99.0
    assert gs.express_on_detection() is False
    assert gs.express_order() == "sequential"
    assert gs.stand_up_straight() is False
    assert gs.gallery_rotate_unidentified() is False


def test_malformed_file_falls_back_to_defaults():
    gs.GUARD_SETTINGS_FILE.write_text("{ not json")
    assert gs.pan_interval_s() == 60.0
    assert gs.express_on_detection() is True
    assert gs.gallery_rotate_unidentified() is True


def test_corrupt_json_all_getters_return_defaults():
    # A truncated / garbage settings file must never raise — every getter
    # silently falls back to its default.
    gs.GUARD_SETTINGS_FILE.write_text("{not json")
    assert gs.pan_interval_s() == 60.0
    assert gs.pan_angle_deg() == 34.0
    assert gs.express_on_detection() is True
    assert gs.express_emotions() == list(gs.ALERT_EMOTION_CHOICES)
    assert gs.express_order() == "random"
    assert gs.stand_up_straight() is True
    assert gs.neutral_head_up() == gs.NEUTRAL_HEAD_UP_DEFAULT
    assert gs.neutral_antenna_angle() == gs.NEUTRAL_ANTENNA_ANGLE_DEFAULT
    assert gs.gallery_rotate_unidentified() is True
    # And the snapshot aggregator stays default too.
    assert gs.settings()["pan_interval_s"] == 60.0


@pytest.mark.parametrize("body", ["123", '"str"', "[1, 2, 3]", "null", "true"])
def test_non_dict_json_falls_back_to_defaults(body):
    # Valid JSON that isn't an object is treated as no settings at all.
    gs.GUARD_SETTINGS_FILE.write_text(body)
    assert gs.pan_interval_s() == 60.0
    assert gs.pan_angle_deg() == 34.0
    assert gs.express_on_detection() is True
    assert gs.express_emotions() == list(gs.ALERT_EMOTION_CHOICES)
    assert gs.express_order() == "random"
    assert gs.stand_up_straight() is True
    assert gs.neutral_head_up() == gs.NEUTRAL_HEAD_UP_DEFAULT
    assert gs.neutral_antenna_angle() == gs.NEUTRAL_ANTENNA_ANGLE_DEFAULT
    assert gs.gallery_rotate_unidentified() is True


# ---- recent_count (M105 — Recent-strip display size) ----------------------


def test_recent_count_default_is_5():
    assert gs.recent_count() == 5
    assert gs.settings()["recent_count"] == 5


def test_recent_count_roundtrip_and_bounds():
    assert gs.set_settings(recent_count=12)[0] is True
    assert gs.recent_count() == 12
    # inclusive bounds
    assert gs.set_settings(recent_count=gs.RECENT_COUNT_MIN)[0] is True
    assert gs.set_settings(recent_count=gs.RECENT_COUNT_MAX)[0] is True
    # out of range rejected (persists nothing new — the last good value sticks)
    assert gs.set_settings(recent_count=0)[0] is False
    assert gs.set_settings(recent_count=gs.RECENT_COUNT_MAX + 1)[0] is False
    assert gs.set_settings(recent_count="nope")[0] is False  # type: ignore[arg-type]
    assert gs.recent_count() == gs.RECENT_COUNT_MAX


def test_recent_count_env_override_wins(monkeypatch):
    gs.set_settings(recent_count=7)
    monkeypatch.setenv("REACHY_GUARD_RECENT_COUNT", "20")
    assert gs.recent_count() == 20
    # env out of range is clamped, not rejected (getters clamp)
    monkeypatch.setenv("REACHY_GUARD_RECENT_COUNT", "999")
    assert gs.recent_count() == gs.RECENT_COUNT_MAX
    monkeypatch.setenv("REACHY_GUARD_RECENT_COUNT", "garbage")
    assert gs.recent_count() == gs.RECENT_COUNT_DEFAULT   # malformed -> default


def test_recent_count_malformed_file_falls_back_to_default():
    gs.GUARD_SETTINGS_FILE.write_text('{"recent_count": "bad"}')
    assert gs.recent_count() == gs.RECENT_COUNT_DEFAULT
    gs.GUARD_SETTINGS_FILE.write_text("{ not json")
    assert gs.recent_count() == gs.RECENT_COUNT_DEFAULT


# ---- panorama_mode (M109 — first-class panorama gallery mode) -------------


def test_panorama_mode_default_is_off():
    assert gs.panorama_mode() is False
    assert gs.settings()["panorama_mode"] is False


def test_panorama_mode_roundtrip():
    assert gs.set_settings(panorama_mode=True)[0] is True
    assert gs.panorama_mode() is True
    assert gs.set_settings(panorama_mode=False)[0] is True
    assert gs.panorama_mode() is False


def test_panorama_mode_env_override_wins(monkeypatch):
    gs.set_settings(panorama_mode=False)
    monkeypatch.setenv("REACHY_GUARD_PANORAMA_MODE", "on")
    assert gs.panorama_mode() is True
    monkeypatch.setenv("REACHY_GUARD_PANORAMA_MODE", "off")
    assert gs.panorama_mode() is False


def test_set_settings_write_failure_reports_not_raises(monkeypatch):
    # A failing disk must surface as (False, message) — never an exception.
    def _boom(data):
        raise OSError("disk full")

    monkeypatch.setattr(gs, "_write", _boom)
    ok, msg = gs.set_settings(pan_interval_s=10)
    assert ok is False
    assert msg  # non-empty error message
    assert "disk full" in msg
