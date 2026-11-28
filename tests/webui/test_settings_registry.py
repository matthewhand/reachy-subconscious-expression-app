"""The settings registry: snapshot shape + each setting's get/put round-trips.

The antenna + autosleep persistent files are redirected to ``tmp_path`` so the
registry's getters/setters operate hermetically.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import antenna, autosleep
from reachy_subconscious_expression_app.behaviours import active_mode
from reachy_subconscious_expression_app.guard import boot as guard_boot
from reachy_subconscious_expression_app.guard import settings as guard_settings
from reachy_subconscious_expression_app.subconscious import (
    micro_expression as micro_expr,
)
from reachy_subconscious_expression_app.tts import normalize
from reachy_subconscious_expression_app.webui import hud
from reachy_subconscious_expression_app.webui import settings_registry as reg
from reachy_subconscious_expression_app.conscious import conv_mcp_settings


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(antenna, "HARD_DISABLE", False)
    monkeypatch.setattr(hud, "HUD_2D_FILE", tmp_path / "hud-2d")
    monkeypatch.setattr(
        conv_mcp_settings, "MCP_IN_CONV_FILE", tmp_path / "mcp-in-conversation")
    monkeypatch.setattr(
        micro_expr, "MICRO_EXPR_MOOD_FILE", tmp_path / "micro-expr-mood")
    monkeypatch.setattr(autosleep, "AUTOSLEEP_FILE", tmp_path / "autosleep.json")
    monkeypatch.setattr(normalize, "NORMALIZE_FILE", tmp_path / "tts-normalize.json")
    monkeypatch.setattr(active_mode, "ACTIVE_MODE_FILE", tmp_path / "active-mode.json")
    monkeypatch.setattr(guard_boot, "GUARD_ON_BOOT_FILE", tmp_path / "guard-on-boot")
    monkeypatch.setattr(
        guard_settings, "GUARD_SETTINGS_FILE", tmp_path / "guard-settings.json")
    for k in ("REACHY_GUARD_PAN_INTERVAL_S",
              "REACHY_GUARD_PAN_ANGLE_DEG",
              "REACHY_GUARD_EXPRESS_ON_DETECTION",
              "REACHY_GUARD_EXPRESS_ORDER",
              "REACHY_GUARD_STAND_UP_STRAIGHT",
              "REACHY_GUARD_GALLERY_ROTATE_UNIDENTIFIED",
              "REACHY_GUARD_RECENT_COUNT",
              "REACHY_GUARD_PANORAMA_MODE"):
        monkeypatch.delenv(k, raising=False)


def test_snapshot_shape_and_defaults():
    snap = reg.snapshot()
    keys = [s["key"] for s in snap]
    assert "antenna" in keys and "autosleep" in keys and "guard_on_boot" in keys

    gob = next(s for s in snap if s["key"] == "guard_on_boot")
    assert gob["value"] == {"enabled": False}   # default off
    assert gob["auto_save"] is True

    ant = next(s for s in snap if s["key"] == "antenna")
    assert ant["auto_save"] is True
    assert ant["value"] == {"enabled": False}           # default off
    assert [f["name"] for f in ant["fields"]] == ["enabled"]
    assert ant["fields"][0]["type"] == "bool"

    aus = next(s for s in snap if s["key"] == "autosleep")
    assert aus["auto_save"] is False
    assert aus["value"] == {"enabled": False, "idle_s": autosleep.DEFAULT_IDLE_S}
    assert [f["name"] for f in aus["fields"]] == ["enabled", "idle_s"]
    assert aus["fields"][1]["enabled_by"] == "enabled"   # idle_s gated on enabled


def test_slack_unprefixed_setting_default_and_roundtrip():
    s = reg.by_key("slack_unprefixed")
    assert s is not None
    assert s.section == "integrations"
    assert s.get() == {"mode": "classify"}
    assert [f.name for f in s.fields] == ["mode"]
    assert s.fields[0].options == ["classify", "ignore"]
    assert s.put({"mode": "ignore"})[0] is True
    assert s.get() == {"mode": "ignore"}
    assert s.put({"mode": "bogus"})[0] is False
    assert s.get() == {"mode": "ignore"}
    assert s.put({"mode": "classify"})[0] is True


def test_guard_settings_in_snapshot_with_defaults():
    snap = reg.snapshot()
    keys = [s["key"] for s in snap]
    for k in ("guard_pan_interval", "guard_pan_angle", "guard_express",
              "guard_stand_up_straight", "guard_gallery_rotate_unidentified"):
        assert k in keys

    pan = next(s for s in snap if s["key"] == "guard_pan_interval")
    assert pan["value"] == {"seconds": 60.0}     # default 60s
    assert pan["auto_save"] is False             # numeric -> explicit save
    assert [f["name"] for f in pan["fields"]] == ["seconds"]

    ang = next(s for s in snap if s["key"] == "guard_pan_angle")
    assert ang["value"] == {"degrees": 34.0}     # default 34° (≈0.6 rad)
    assert ang["auto_save"] is False
    assert [f["name"] for f in ang["fields"]] == ["degrees"]

    ex = next(s for s in snap if s["key"] == "guard_express")
    assert ex["value"]["enabled"] is True        # default on
    assert ex["value"]["order"] == "random"
    assert ex["value"]["emotions"] == ex["value"]["choices"]  # all by default
    assert ex["auto_save"] is True

    st = next(s for s in snap if s["key"] == "guard_stand_up_straight")
    assert st["value"]["enabled"] is True        # default on
    assert [f["name"] for f in st["fields"]] == [
        "enabled", "neutral_head_up", "neutral_antenna_angle"]
    assert st["auto_save"] is False              # has numeric fields

    gr = next(s for s in snap if s["key"] == "guard_gallery_rotate_unidentified")
    assert gr["value"] == {"enabled": True}      # default on
    assert gr["auto_save"] is True


def test_guard_pan_interval_put_roundtrip_and_validation():
    s = reg.by_key("guard_pan_interval")
    ok, err = s.put({"seconds": 90})
    assert ok is True and err == ""
    assert s.get() == {"seconds": 90.0}
    assert s.put({"seconds": -1})[0] is False        # out of range
    assert s.put({})[0] is False                     # missing field


def test_guard_pan_angle_put_roundtrip_and_validation():
    s = reg.by_key("guard_pan_angle")
    assert s.put({"degrees": 45})[0] is True
    assert s.get() == {"degrees": 45.0}
    assert s.put({"degrees": 0})[0] is False         # below min
    assert s.put({})[0] is False                     # missing field


def test_guard_express_partial_puts():
    ex = reg.by_key("guard_express")
    assert ex.put({"enabled": False})[0] is True
    assert ex.get()["enabled"] is False
    assert ex.put({"order": "sequential"})[0] is True
    assert ex.get()["order"] == "sequential"
    pick = list(ex.get()["choices"][:1])
    assert ex.put({"emotions": pick})[0] is True
    assert ex.get()["emotions"] == pick
    assert ex.put({"order": "bogus"})[0] is False    # validated
    assert ex.put({})[0] is False                    # empty payload rejected


def test_guard_stand_partial_puts():
    st = reg.by_key("guard_stand_up_straight")
    assert st.put({"enabled": False})[0] is True
    assert st.get()["enabled"] is False
    assert st.put({"neutral_head_up": 0.1})[0] is True
    assert st.get()["neutral_head_up"] == 0.1
    assert st.put({"neutral_antenna_angle": 99})[0] is False  # out of range


def test_guard_stand_put_empty_payload_rejected():
    ok, err = reg._guard_stand_put({})
    assert ok is False and err


def test_guard_express_put_empty_payload_rejected():
    ok, err = reg._guard_express_put({})
    assert ok is False and err


def test_guard_express_help_matches_exposed_fields():
    """Honesty: help must not claim a Guard-tab emotion/order picker unless
    those knobs are actually exposed as registry fields (Settings UI only
    renders ``fields``). Defaults for pool/order may still be described."""
    ex = reg.by_key("guard_express")
    assert ex is not None
    field_names = {f.name for f in ex.fields}
    help_l = ex.help.lower()
    if "emotions" not in field_names and "order" not in field_names:
        # No picker/order controls on Settings → do not claim them.
        assert "guard tab" not in help_l
        assert "eligible" not in help_l
        assert "pick which" not in help_l
    # Card always exposes at least the enabled toggle today.
    assert "enabled" in field_names


def test_guard_express_settings_page_exposes_enabled_only():
    """GET /config (what /settings cards load) has enabled only unless product
    chooses to expose emotions/order knobs; page template binds field testids
    from registry fields (no hard-coded guard_express-emotions/order)."""
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server

    c = TestClient(server.app)
    cfg = c.get("/config")
    assert cfg.status_code == 200
    body = next(s for s in cfg.json()["settings"] if s["key"] == "guard_express")
    names = [f["name"] for f in body["fields"]]
    assert names == ["enabled"]
    assert "emotions" not in names and "order" not in names
    # Help shipped to the browser must match the same honesty rule.
    help_l = body["help"].lower()
    assert "guard tab" not in help_l
    assert "eligible" not in help_l

    page = c.get("/settings")
    assert page.status_code == 200
    # Generic card stamps testids from field names — no bespoke emotion/order
    # controls hard-coded for this key.
    assert "guard_express-emotions" not in page.text
    assert "guard_express-order" not in page.text
    assert "'setting-' + s.key" in page.text
    assert "s.key + '-' + f.name" in page.text


def test_guard_gallery_rotate_put_roundtrip():
    gr = reg.by_key("guard_gallery_rotate_unidentified")
    assert gr.put({"enabled": False})[0] is True
    assert gr.get() == {"enabled": False}


# ---- guard_recent_count (M105 — recent-strip display size) ----------------


def test_guard_recent_count_in_snapshot_default_5():
    snap = reg.snapshot()
    rc = next(s for s in snap if s["key"] == "guard_recent_count")
    assert rc["value"] == {"count": 5}            # default 5
    assert rc["auto_save"] is False               # numeric -> explicit save
    assert rc["tier"] == "family"
    assert [f["name"] for f in rc["fields"]] == ["count"]
    assert rc["fields"][0]["type"] == "number"
    assert rc["fields"][0]["min"] == 1


def test_guard_recent_count_put_roundtrip_and_bounds():
    rc = reg.by_key("guard_recent_count")
    ok, err = rc.put({"count": 12})
    assert ok is True and err == ""
    assert rc.get() == {"count": 12}
    # bounds: 1..50 inclusive
    assert rc.put({"count": 1})[0] is True
    assert rc.put({"count": 50})[0] is True
    assert rc.put({"count": 0})[0] is False       # below min
    assert rc.put({"count": 51})[0] is False      # above max
    assert rc.put({"count": "abc"})[0] is False   # non-integer
    assert rc.put({})[0] is False                 # missing field


# ---- guard_panorama_mode (M109 — first-class panorama gallery mode) --------


def test_guard_panorama_mode_in_snapshot_default_off():
    snap = reg.snapshot()
    s = next(x for x in snap if x["key"] == "guard_panorama_mode")
    assert s["value"] == {"enabled": False}       # default OFF (recent strip)
    assert s["auto_save"] is True                 # single bool -> instant save
    assert s["tier"] == "family"
    assert s["section"] == "vision"               # M106 "Vision & guard"
    assert [f["name"] for f in s["fields"]] == ["enabled"]
    assert s["fields"][0]["type"] == "bool"


def test_guard_panorama_mode_put_roundtrip_and_persists():
    s = reg.by_key("guard_panorama_mode")
    ok, err = s.put({"enabled": True})
    assert ok is True and err == ""
    assert s.get() == {"enabled": True}
    # persisted to the guard settings file (survives a reboot)
    assert guard_settings.panorama_mode() is True
    ok, _ = s.put({"enabled": False})
    assert ok and s.get() == {"enabled": False}
    assert guard_settings.panorama_mode() is False


def test_guard_panorama_mode_put_rejects_missing_key():
    s = reg.by_key("guard_panorama_mode")
    ok, err = s.put({})
    assert not ok and "enabled" in err


def test_by_key():
    assert reg.by_key("antenna").key == "antenna"
    assert reg.by_key("nope") is None


# ---- Field.max — the UI number bounds mirror server-side validation -------


def _field(key: str, name: str) -> reg.Field:
    s = reg.by_key(key)
    return next(f for f in s.fields if f.name == name)


def test_number_fields_carry_max_matching_server_validation():
    assert _field("audio_normalize", "target").max == 1
    assert _field("guard_pan_angle", "degrees").max == 90
    assert _field("guard_stand_up_straight", "neutral_head_up").max == 30
    assert _field("guard_stand_up_straight", "neutral_antenna_angle").max == 2.0


def test_fields_without_upper_bound_have_max_none():
    assert _field("autosleep", "idle_s").max is None
    assert _field("guard_pan_interval", "seconds").max is None


def test_antenna_put_roundtrip():
    s = reg.by_key("antenna")
    ok, err = s.put({"enabled": True})
    assert ok is True and err == ""
    assert s.get() == {"enabled": True}


def test_antenna_put_bad_payload():
    ok, err = reg.by_key("antenna").put({})  # missing 'enabled'
    assert ok is False and err


def test_autosleep_put_roundtrip():
    s = reg.by_key("autosleep")
    ok, _ = s.put({"enabled": True, "idle_s": 90})
    assert ok is True
    assert s.get() == {"enabled": True, "idle_s": 90.0}


def test_autosleep_put_rejects_bad_values():
    s = reg.by_key("autosleep")
    assert s.put({"enabled": True, "idle_s": 0})[0] is False
    assert s.put({"enabled": True, "idle_s": "abc"})[0] is False


def test_autosleep_put_partial_toggles_keep_idle_s():
    """The UI omits enabled_by-gated fields when their master is off, so a
    bare {enabled: ...} PUT must keep the stored idle_s (absent = unchanged)."""
    s = reg.by_key("autosleep")
    assert s.put({"enabled": True, "idle_s": 90})[0] is True
    assert s.put({"enabled": False})[0] is True
    assert s.get() == {"enabled": False, "idle_s": 90.0}
    assert s.put({})[0] is False                     # empty payload rejected


def test_view_survives_a_broken_getter():
    def _boom():
        raise RuntimeError("getter blew up")

    bad = reg.Setting(key="x", label="X", help="", fields=[],
                      get=_boom, put=lambda v: (True, ""))
    assert bad.view()["value"] == {}   # best-effort, no raise


# ---- notify_* settings (the /notify toggles as registry entries) ----------


@pytest.fixture
def _notify_isolation(tmp_path, monkeypatch):
    """Redirect all three notify override files to tmp paths."""
    from reachy_subconscious_expression_app import notifications as notif_mod
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE",
                        tmp_path / "batch-llm")
    monkeypatch.setattr(notif_mod, "INTERPRET_MODE_FILE",
                        tmp_path / "interpret-mode")
    monkeypatch.setattr(notif_mod, "INTRO_POOL_MODE_FILE",
                        tmp_path / "intro-pool")


def test_notify_settings_in_snapshot_with_defaults(_notify_isolation):
    snap = {s["key"]: s for s in reg.snapshot()}
    batch = snap["notify_batch_summary_llm"]
    assert batch["value"] == {"enabled": True}          # default on
    assert batch["auto_save"] is True
    assert batch["resettable"] is True

    brief = snap["notify_interpret_mode"]
    assert brief["value"] == {"enabled": True}          # default on
    assert brief["resettable"] is True

    pool = snap["notify_intro_pool"]
    assert pool["value"] == {"mode": "by_source"}       # default
    f = pool["fields"][0]
    assert f["type"] == "choice"
    assert f["options"] == ["fixed", "by_source", "random_pool"]
    assert pool["resettable"] is True

    # the plain persistent settings are NOT resettable (no baked-in override)
    assert snap["antenna"]["resettable"] is False


def test_notify_batch_llm_put_and_clear(_notify_isolation):
    s = reg.by_key("notify_batch_summary_llm")
    ok, err = s.put({"enabled": False})
    assert ok, err
    assert s.get() == {"enabled": False}
    assert s.clear() is True                            # override removed
    assert s.get() == {"enabled": True}                 # back to default
    assert s.clear() is False                           # nothing left to clear


def test_notify_interpret_put_and_clear(_notify_isolation):
    s = reg.by_key("notify_interpret_mode")
    ok, _ = s.put({"enabled": False})
    assert ok
    assert s.get() == {"enabled": False}
    assert s.clear() is True
    assert s.get() == {"enabled": True}


def test_notify_intro_pool_put_validates_and_clears(_notify_isolation):
    s = reg.by_key("notify_intro_pool")
    ok, _ = s.put({"mode": "random_pool"})
    assert ok
    assert s.get() == {"mode": "random_pool"}
    ok, err = s.put({"mode": "bogus"})
    assert not ok and "bogus" in err
    ok, err = s.put({})
    assert not ok
    assert s.clear() is True
    assert s.get() == {"mode": "by_source"}


# --- M92 — 2D HUD toggle ---------------------------------------------------


def test_hud_2d_in_snapshot_default_on():
    snap = reg.snapshot()
    s = next(x for x in snap if x["key"] == "hud_2d")
    assert s["value"] == {"enabled": True}      # default ON
    assert s["auto_save"] is True               # single bool -> instant save
    assert s["tier"] == "family"
    assert [f["name"] for f in s["fields"]] == ["enabled"]
    assert s["fields"][0]["type"] == "bool"


def test_hud_2d_put_roundtrip_and_persists():
    setting = reg.by_key("hud_2d")
    ok, err = setting.put({"enabled": False})
    assert ok and err == ""
    assert setting.get() == {"enabled": False}
    # persisted to the file-backed toggle (survives a reboot)
    assert hud.HUD_2D_FILE.read_text().strip() == "off"
    ok, _ = setting.put({"enabled": True})
    assert ok and setting.get() == {"enabled": True}


def test_hud_2d_put_rejects_missing_key():
    setting = reg.by_key("hud_2d")
    ok, err = setting.put({})
    assert not ok and "enabled" in err


# ---- mcp_in_conversation (M97 master toggle, default ON) -------------------

def test_mcp_in_conversation_in_snapshot_default_on():
    snap = reg.snapshot()
    s = next(x for x in snap if x["key"] == "mcp_in_conversation")
    assert s["value"] == {"enabled": True}      # default ON (ships live)
    assert s["auto_save"] is True               # single bool -> instant save
    assert s["tier"] == "family"
    assert [f["name"] for f in s["fields"]] == ["enabled"]
    assert s["fields"][0]["type"] == "bool"


def test_mcp_in_conversation_put_roundtrip_and_persists():
    setting = reg.by_key("mcp_in_conversation")
    ok, err = setting.put({"enabled": False})
    assert ok and err == ""
    assert setting.get() == {"enabled": False}
    # persisted to the file-backed toggle (survives a reboot)
    assert conv_mcp_settings.MCP_IN_CONV_FILE.read_text().strip() == "off"
    ok, _ = setting.put({"enabled": True})
    assert ok and setting.get() == {"enabled": True}


def test_mcp_in_conversation_put_rejects_missing_key():
    setting = reg.by_key("mcp_in_conversation")
    ok, err = setting.put({})
    assert not ok and "enabled" in err


# ---- micro_expr_mood (M27 follow-up: mood-aware micro-expressions) ---------

def test_micro_expr_mood_in_snapshot_default_off():
    snap = reg.snapshot()
    s = next(x for x in snap if x["key"] == "micro_expr_mood")
    assert s["value"] == {"enabled": False}       # default OFF: M87 rotation
    assert s["auto_save"] is True                 # single-bool -> instant save
    assert s["tier"] == "family"
    assert [f["name"] for f in s["fields"]] == ["enabled"]
    assert s["fields"][0]["type"] == "bool"
    assert s["resettable"] is False


def test_micro_expr_mood_put_roundtrip_and_persists():
    s = reg.by_key("micro_expr_mood")
    ok, err = s.put({"enabled": True})
    assert ok and err == ""
    assert s.get() == {"enabled": True}
    assert micro_expr.MICRO_EXPR_MOOD_FILE.read_text() == "on"
    assert micro_expr.mood_aware_enabled() is True

    ok, _ = s.put({"enabled": False})
    assert ok
    assert s.get() == {"enabled": False}
    assert micro_expr.mood_aware_enabled() is False


def test_micro_expr_mood_put_rejects_missing_key():
    s = reg.by_key("micro_expr_mood")
    ok, err = s.put({})
    assert not ok and err


# ---- active_mode (self-engage; dance toggle must round-trip honestly) -----

def test_active_mode_in_snapshot_default_off():
    snap = reg.snapshot()
    s = next(x for x in snap if x["key"] == "active_mode")
    assert s["value"]["enabled"] is False            # documented DEFAULT OFF
    assert s["value"]["dance_on_person_detection"] is True
    names = [f["name"] for f in s["fields"]]
    assert "dance_on_person_detection" in names      # exposed so PUTs round-trip
    dance = next(f for f in s["fields"] if f["name"] == "dance_on_person_detection")
    assert dance["type"] == "bool"
    assert dance["enabled_by"] == "enabled"


def test_active_mode_put_roundtrip_persists_dance():
    s = reg.by_key("active_mode")
    ok, err = s.put({"enabled": True, "min_level": "normal",
                     "presence_grace_s": 900, "cooldown_s": 30,
                     "dance_on_person_detection": True})
    assert ok, err
    assert s.get()["dance_on_person_detection"] is True
    ok, err = s.put({"enabled": True, "min_level": "normal",
                     "presence_grace_s": 900, "cooldown_s": 30,
                     "dance_on_person_detection": False})
    assert ok, err
    got = s.get()
    assert got["dance_on_person_detection"] is False
    # persisted to file (survives reboot) — not force-reset to the default
    import json as _json
    on_disk = _json.loads(active_mode.ACTIVE_MODE_FILE.read_text())
    assert on_disk["dance_on_person_detection"] is False


def test_active_mode_put_absent_dance_keeps_stored_value():
    """A PUT without dance_on_person_detection must NOT force-reset it to the
    default True — absent means unchanged."""
    s = reg.by_key("active_mode")
    assert s.put({"enabled": True, "min_level": "normal",
                  "presence_grace_s": 900, "cooldown_s": 30,
                  "dance_on_person_detection": False})[0] is True
    ok, err = s.put({"enabled": False})
    assert ok, err
    got = s.get()
    assert got["enabled"] is False
    assert got["dance_on_person_detection"] is False


def test_active_mode_put_empty_payload_rejected():
    ok, err = reg._active_mode_put({})
    assert ok is False and err


# ---- M106 — collapsible domain sections -----------------------------------


def test_view_exposes_section():
    """Every snapshot entry carries a `section` id the Settings page groups by,
    and it is one of the declared SECTIONS ids."""
    valid = {s.id for s in reg.SECTIONS}
    for v in reg.snapshot():
        assert "section" in v, v["key"]
        assert v["section"] in valid, (v["key"], v["section"])


def test_setting_section_defaults_to_behaviour():
    """An unassigned Setting falls back to DEFAULT_SECTION (the catch-all
    Behaviour bucket) so a newly-added entry still renders somewhere."""
    assert reg.DEFAULT_SECTION == "behaviour"
    s = reg.Setting(key="x", label="X", help="", fields=[],
                    get=lambda: {}, put=lambda v: (True, ""))
    assert s.section == "behaviour"
    assert s.view()["section"] == "behaviour"


def test_unknown_section_degrades_to_default_in_view():
    """A typo'd section id degrades to the default bucket in view() so the
    card never silently vanishes off the page."""
    s = reg.Setting(key="x", label="X", help="", fields=[],
                    get=lambda: {}, put=lambda v: (True, ""),
                    section="nonsense")
    assert s.view()["section"] == reg.DEFAULT_SECTION


def test_sections_list_is_ordered_and_unique():
    ids = [s.id for s in reg.SECTIONS]
    assert ids == ["audio", "vision", "behaviour", "integrations", "display"]
    assert len(set(ids)) == len(ids)
    # order field is a strict ascending sort key
    assert [s.order for s in reg.SECTIONS] == sorted(s.order for s in reg.SECTIONS)
    # section_label resolves a known id and falls back to the id otherwise
    assert reg.section_label("audio") == "Audio & voice"
    assert reg.section_label("missing") == "missing"


def test_section_assignment_is_the_documented_mapping():
    """The M106 section -> setting-keys mapping (the design's bucketing). Updated for complete high-level logical buckets matching SETTINGS_NAV groups (no unassigned/misplaced)."""
    by_section: dict[str, set[str]] = {}
    for v in reg.snapshot():
        by_section.setdefault(v["section"], set()).add(v["key"])

    assert by_section["audio"] == {
        "antenna", "audio_normalize", "processing_scope", "tts_enabled",
        "voice_backend",
    }
    assert by_section["vision"] == {
        "guard_on_boot", "guard_pan_interval", "guard_pan_angle",
        "guard_express", "guard_stand_up_straight",
        "guard_gallery_rotate_unidentified", "guard_recent_count",
        "guard_panorama_mode",
    }
    assert by_section["behaviour"] == {
        "autosleep", "notify_batch_summary_llm", "notify_interpret_mode",
        "notify_intro_pool", "boot_announce", "notify_expression", "idle_mode",
        "active_mode", "wave_to_chat", "micro_expr_mood",
    }
    assert by_section["integrations"] == {"mcp_in_conversation", "slack_unprefixed"}
    assert by_section["display"] == {"hud_2d", "topbar_thumb"}


# ---- wave_to_chat (issue #48) -----------------------------------------------

def test_wave_to_chat_in_snapshot_default_on():
    s = next(x for x in reg.snapshot() if x["key"] == "wave_to_chat")
    assert s["value"] == {"enabled": True, "cooldown_s": 30.0, "min_waves": 1}
    assert [f["name"] for f in s["fields"]] == ["enabled", "cooldown_s", "min_waves"]
    assert s["section"] == "behaviour"


def test_wave_to_chat_put_roundtrip_and_validation():
    s = reg.by_key("wave_to_chat")
    ok, err = s.put({"enabled": False, "cooldown_s": 45, "min_waves": 3})
    assert ok, err
    assert s.get() == {"enabled": False, "cooldown_s": 45.0, "min_waves": 3}
    assert s.put({})[0] is False
    assert s.put({"cooldown_s": -1})[0] is False
    assert s.put({"min_waves": "x"})[0] is False
    assert s.get()["cooldown_s"] == 45.0
