"""Issue #65 — voice self-configuration tools: allow-list, clamp, persistence,
spoken confirmation, no credentials / network."""
from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.behaviours import listening, sleep_lock
from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst
from reachy_subconscious_expression_app.core import live_contracts, user_settings
from reachy_subconscious_expression_app.subconscious import service as sub_service


def _call(tool, **kw):
    return asyncio.new_event_loop().run_until_complete(tool(None, **kw))


def test_tool_set_is_exactly_the_documented_allow_list():
    assert tuple(t.name for t in cst.build_tools()) == cst.TOOL_NAMES
    blob = json.dumps([t.spec() for t in cst.build_tools()]).lower()
    for bad in ("password", "api_key", "token", "wifi", "ssid", "base_url",
                "secret", "network"):
        assert bad not in blob
    for t in cst.build_tools():
        s = t.spec()
        assert s["type"] == "function" and s["name"] == t.name
        assert "required" in s["parameters"]


def test_every_mutating_tool_asks_for_spoken_confirmation():
    for t in cst.build_tools():
        if t.name not in ("report_settings", "get_mode"):
            assert "aloud" in t.description


# ---- idle times ---------------------------------------------------------------

def test_set_idle_rest_time_persists_and_drives_the_consumer():
    r = _call(cst.SetIdleRestTimeTool(), seconds=45)
    assert r["ok"] and "45 seconds" in r["say"]
    assert user_settings.get("statue_rest_s") == 45.0
    assert sub_service.statue_rest_s() == 45.0          # consumer reads it live


def test_minutes_and_clamps():
    r = _call(cst.SetIdleRestTimeTool(), minutes=2)
    assert user_settings.get("statue_rest_s") == 120.0 and "2 minutes" in r["say"]
    _call(cst.SetIdleRestTimeTool(), seconds=1)
    assert user_settings.get("statue_rest_s") == 5.0
    _call(cst.SetIdleSleepTimeTool(), minutes=0.1)
    assert user_settings.get("idle_sleep_s") == 60.0
    _call(cst.SetIdleSleepTimeTool(), minutes=10 ** 6)
    assert user_settings.get("idle_sleep_s") == 86400.0


def test_missing_or_garbage_duration_is_refused_without_writing():
    r = _call(cst.SetIdleRestTimeTool())
    assert not r["ok"] and r["say"]
    r = _call(cst.SetIdleSleepTimeTool(), seconds="soon")
    assert not r["ok"]
    assert user_settings.all_settings() == {}


def test_idle_sleep_setting_reaches_the_guardian(env=None):
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = Guardian.__new__(Guardian)
    g.t_idle_sleep_s = 300.0
    assert g._idle_sleep_s() == 300.0
    _call(cst.SetIdleSleepTimeTool(), minutes=10)
    assert g._idle_sleep_s() == 600.0


def test_noise_wake_return_setting_reaches_the_guardian():
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = Guardian.__new__(Guardian)
    g.t_idle_sleep_s = 300.0
    g._wake_origin = "noise"
    g._wake_return_upgraded = False
    r = _call(cst.SetNoiseWakeReturnTimeTool(), seconds=30)
    assert r["ok"] and r["noise_wake_return_s"] == 30.0
    assert g._return_to_sleep_s() == 30.0


# ---- noise wake ----------------------------------------------------------------

def test_set_noise_wake():
    r = _call(cst.SetNoiseWakeTool(), enabled=False)
    assert "off" in r["say"] and user_settings.get("noise_wake_enabled") is False
    r = _call(cst.SetNoiseWakeTool(), enabled=True, sensitivity="high")
    assert "on" in r["say"] and "high" in r["say"]
    assert user_settings.get("noise_wake_sensitivity") == "high"
    assert not _call(cst.SetNoiseWakeTool())["ok"]
    assert not _call(cst.SetNoiseWakeTool(), sensitivity="ultra")["ok"]


# ---- wake word listening --------------------------------------------------------

def test_wake_listening_off_is_voice_owned_and_stated_aloud():
    r = _call(cst.SetWakeListeningTool(), enabled=False)
    assert r["ok"] and "OFF" in r["say"] and "reboot" in r["say"]
    assert listening.enabled() is False and listening.voice_owned_off()
    assert listening.reset_on_boot() is False        # survives a boot
    r = _call(cst.SetWakeListeningTool(), enabled=True)
    assert listening.enabled() is True and "on" in r["say"].lower()


def test_wake_listening_during_chat_applies_after_the_chat():
    listening.set_enabled(True)
    listening.suspend_for_conversation()
    r = _call(cst.SetWakeListeningTool(), enabled=False)
    assert "once this chat ends" in r["say"]
    listening.restore_after_conversation()
    assert listening.enabled() is False and listening.voice_owned_off()


def test_wake_listening_requires_explicit_value():
    assert not _call(cst.SetWakeListeningTool())["ok"]
    assert listening.enabled() is True


# ---- volume ------------------------------------------------------------------------

def test_volume_preference_applies_now_clamps_and_drives_restore():
    applied = []
    t = cst.SetVolumePreferenceTool(apply=applied.append)
    r = _call(t, percent=40)
    assert r["ok"] and "40 percent" in r["say"] and applied == [40]
    assert user_settings.get("volume_pct") == 40
    _call(t, percent=0)
    assert user_settings.get("volume_pct") == 5          # never fully silent
    from reachy_subconscious_expression_app.audio.volume import VolumeController
    calls = []

    class _V(VolumeController):
        def set_percent(self, p):
            calls.append(p)
            return True
    user_settings.set_value("volume_pct", 55)
    _V().restore_full()
    assert calls[-1] == 55
    user_settings.clear("volume_pct")
    _V().restore_full()
    assert calls[-1] == 100


def test_boot_volume_uses_preference(monkeypatch):
    from reachy_subconscious_expression_app.audio import boot_volume
    user_settings.set_value("volume_pct", 70)
    assert boot_volume.target_percent() == 70


def test_volume_apply_failure_still_saves_preference():
    def boom(p):
        raise RuntimeError("no mixer")
    r = _call(cst.SetVolumePreferenceTool(apply=boom), percent=33)
    assert r["ok"] and user_settings.get("volume_pct") == 33


# ---- unlock + report ----------------------------------------------------------------

def test_unlock_sleep_writes_the_verb(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    r = _call(cst.UnlockSleepTool())
    assert r["ok"] and "cleared" in r["say"]
    assert live_contracts.drain_guardian_requests(
        live_contracts.guardian_request_file()) == [("sleep_unlock", None)]
    assert not _call(cst.UnlockSleepTool(signal=lambda: False))["ok"]


def test_set_think_cue_defaults_to_live_scope(monkeypatch):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.expression import think_cue as tc
    ps.set_scope("lan")
    r = _call(cst.SetThinkCueTool(), mode="motion")
    assert r["ok"] and r["scope"] == "lan" and r["think_cue"] == "motion"
    assert "motion" in r["say"]
    assert user_settings.get("think_cue_lan") == "motion"
    r = _call(cst.SetThinkCueTool(), mode="off", scope="cloud")
    assert r["ok"] and r["scope"] == "cloud"
    assert user_settings.get("think_cue_cloud") == "off"
    assert tc.resolved_mode("lan") == "motion"
    assert not _call(cst.SetThinkCueTool(), mode="wiggle")["ok"]


def test_report_settings_reads_everything_back(tmp_path):
    _call(cst.SetIdleRestTimeTool(), seconds=90)
    _call(cst.SetNoiseWakeTool(), enabled=True, sensitivity="low")
    _call(cst.SetWakeListeningTool(), enabled=False)
    r = _call(cst.ReportSettingsTool())
    assert r["ok"] and r["statue_rest_s"] == 90.0
    assert r["noise_wake_enabled"] is True and r["noise_wake_sensitivity"] == "low"
    assert r["wake_listening"] is False and r["sleep_locked"] is False
    assert "Wake words are off" in r["say"] and "low" in r["say"]


def test_report_never_exposes_secrets(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-supersecret")
    r = _call(cst.ReportSettingsTool())
    assert "sk-supersecret" not in json.dumps(r)


# ---- registry install -------------------------------------------------------------------

def test_install_and_remove_restore_conv_registry(monkeypatch):
    core = types.ModuleType("core_tools")
    core.ALL_TOOLS = {"camera": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}]
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools.core_tools", core)
    tools.core_tools = core
    tok = cst.install_settings_tools()
    assert set(cst.TOOL_NAMES) <= set(core.ALL_TOOLS) and "camera" in core.ALL_TOOLS
    assert {s["name"] for s in core.ALL_TOOL_SPECS} >= set(cst.TOOL_NAMES)
    cst.remove_settings_tools(tok)
    assert set(core.ALL_TOOLS) == {"camera"}
    assert [s["name"] for s in core.ALL_TOOL_SPECS] == ["camera"]
    cst.remove_settings_tools(None)         # safe
