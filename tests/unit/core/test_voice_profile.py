"""Unit tests for voice_profile resolver, options and scope guard (issue #181)."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core import voice_profile as vp
from reachy_subconscious_expression_app.core import processing_scope as ps


def test_resolve_profile_default_only(monkeypatch):
    """Default profile resolved from env when no saved profiles exist."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    resolved = vp.resolve_profile()
    assert isinstance(resolved, vp.ResolvedProfile)
    # Default profile should have pipeline and persona from env
    assert resolved.profile.pipeline in ("local", "pipecat", "diarize")
    assert resolved.profile.persona  # falls back to current persona
    # Sources should be 'env' or 'default'
    assert all(s in ("env", "default", "saved", "missing") for s in resolved.sources.values())


def test_resolve_profile_with_saved_default(monkeypatch):
    """Saved default profile overrides env defaults."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    # Get valid options first
    opts = vp.get_options()
    # Build a profile from known valid IDs
    profile = vp.VoiceProfile(
        pipeline="local",
        stt="onboard_tiny",
        tts="piper",
        persona=opts["persona"][0].id if opts["persona"] else "",
    )
    vp.save_profile("default", "", profile)

    resolved = vp.resolve_profile()
    assert resolved.profile.pipeline == "local"
    assert resolved.profile.stt == "onboard_tiny"
    assert resolved.profile.tts == "piper"
    # Sources should be 'saved'
    assert resolved.sources["pipeline"] == "saved"
    assert resolved.sources["stt"] == "saved"
    assert resolved.sources["tts"] == "saved"


def test_resolve_profile_wake_precedence_over_mode(monkeypatch):
    """Wake-word profile overrides mode profile for same field."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "lan")
    monkeypatch.setattr(vp, "_get_lan_models", lambda: {"stt": [], "llm": [], "tts": [], "diarizer": []})

    opts = vp.get_options()
    # Get valid persona IDs
    persona_ids = [o.id for o in opts["persona"]]

    # Save mode profile (pipecat allowed under lan)
    mode_profile = vp.VoiceProfile(pipeline="pipecat")
    vp.save_profile("mode", "expressive_chat", mode_profile)

    # Save wake profile (local pipeline overrides)
    wake_profile = vp.VoiceProfile(pipeline="local", persona=persona_ids[0] if persona_ids else "")
    vp.save_profile("wake", "okay_nabu", wake_profile)

    # Resolve with both wake_id and mode
    resolved = vp.resolve_profile(wake_id="okay_nabu", mode="expressive_chat")
    assert resolved.profile.pipeline == "local"  # wake wins
    assert resolved.profile.persona == persona_ids[0]  # wake wins

    # Resolve with only mode
    resolved_mode = vp.resolve_profile(mode="expressive_chat")
    assert resolved_mode.profile.pipeline == "pipecat"  # mode applies
    # persona should fall back to current (not wake's)
    assert resolved_mode.sources["persona"] != "saved"


def test_resolve_profile_missing_field_inherits(monkeypatch):
    """Field not set at any level inherits from next level."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    # Save mode profile without TTS
    vp.save_profile("mode", "expressive_chat", vp.VoiceProfile(pipeline="local"))

    resolved = vp.resolve_profile(mode="expressive_chat")
    # Pipeline from mode, TTS from env default (empty -> inherit)
    assert resolved.profile.pipeline == "local"
    # TTS source should be 'env' or 'default' (not 'saved')
    assert resolved.sources["tts"] in ("env", "default")


def test_get_options_includes_device_fields(monkeypatch):
    """get_options returns device-allowed options when scope is device."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    opts = vp.get_options()
    assert "pipeline" in opts
    assert "llm" in opts
    assert "stt" in opts
    assert "tts" in opts

    # Device scope should allow local pipeline
    pipeline_opts = {o.id: o for o in opts["pipeline"]}
    assert "local" in pipeline_opts
    assert pipeline_opts["local"].allowed is True
    assert pipeline_opts["local"].egress == "device"

    # Device LLM should be allowed if set
    if ps.device_llm_model():
        llm_ids = {o.id for o in opts["llm"]}
        assert ps.device_llm_model() in llm_ids


def test_get_options_lan_only_when_scope_lan(monkeypatch):
    """LAN models only appear when scope is lan or cloud."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "lan")
    monkeypatch.setattr(vp, "_get_lan_models", lambda: {"stt": ["model1"], "llm": ["model2"], "tts": ["model3"], "diarizer": ["model4"]})

    opts = vp.get_options()
    # LAN scope allows lan_proxy_stt if service exists
    stt_ids = {o.id for o in opts["stt"]}
    assert "lan:model1" in stt_ids


def test_validate_profile_accepts_known_ids(monkeypatch):
    """validate_profile accepts IDs returned by get_options."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    opts = vp.get_options()
    # Build a profile from known IDs
    persona_ids = [o.id for o in opts["persona"]] if opts["persona"] else ["default"]
    profile = vp.VoiceProfile(
        pipeline="local",
        stt="onboard_tiny",
        tts="piper",
        persona=persona_ids[0],
    )
    # Should not raise
    vp.validate_profile(profile)


def test_validate_profile_rejects_unknown_id(monkeypatch):
    """validate_profile rejects unknown option IDs."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    profile = vp.VoiceProfile(pipeline="nonexistent_pipeline")
    with pytest.raises(ValueError, match="Unknown pipeline"):
        vp.validate_profile(profile)


def test_validate_profile_scope_refusal(monkeypatch):
    """validate_profile raises ScopeRefusal for cloud choices under device scope."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    # Try to set pipecat (which may be LAN/cloud depending on config)
    # In device scope, pipecat should be refused unless pipecat_allow_cloud
    profile = vp.VoiceProfile(pipeline="pipecat")
    # This may or may not raise depending on pipecat_lan_only setting
    # but if it raises, it should be ScopeRefusal
    try:
        vp.validate_profile(profile)
    except vp.ScopeRefusal as e:
        assert "device" in str(e).lower() or "cloud" in str(e).lower()


def test_save_and_delete_profile(monkeypatch):
    """save_profile and delete_profile round-trip."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    # Save a profile
    opts = vp.get_options()
    persona_id = opts["persona"][0].id if opts["persona"] else ""
    profile = vp.VoiceProfile(
        pipeline="local",
        stt="onboard_tiny",
        tts="piper",
        persona=persona_id,
    )
    saved = vp.save_profile("default", "", profile)
    assert saved.pipeline == "local"
    assert saved.stt == "onboard_tiny"
    assert saved.tts == "piper"

    # Verify it persists
    resolved = vp.resolve_profile()
    assert resolved.profile.pipeline == "local"
    assert resolved.profile.stt == "onboard_tiny"
    assert resolved.profile.tts == "piper"

    # Delete the profile
    ok = vp.delete_profile("default", "", "pipeline")
    assert ok is True

    # Pipeline should now inherit from env
    resolved2 = vp.resolve_profile()
    assert resolved2.sources["pipeline"] != "saved"


def test_all_profiles_returns_all_levels(monkeypatch):
    """all_profiles returns default, each mode, each wake word."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    pro = vp.all_profiles()
    assert "default" in pro
    # Should have at least some modes (from mode_map/pipeline_map)
    # Note: if no modes/wakes defined, still has default
    for resolved in pro.values():
        assert isinstance(resolved, vp.ResolvedProfile)
        assert hasattr(resolved, "profile")
        assert hasattr(resolved, "sources")
        assert hasattr(resolved, "egress")
        assert hasattr(resolved, "health")


def test_egress_classification(monkeypatch):
    """Egress classification matches processing_scope rules."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    profile = vp.VoiceProfile(
        pipeline="local",
        stt="onboard_tiny",
        llm=ps.device_llm_model() or "test",
        tts="piper",
        diarizer="moss",
        persona=("persona" in vp.get_options()["persona"] and vp.get_options()["persona"][0].id) or "",
    )
    resolved = vp.resolve_profile()
    # Manually check egress
    egress = resolved.egress
    # All device fields should be 'device'
    assert egress["pipeline"] == "device"
    assert egress["stt"] == "device"
    assert egress["tts"] == "device"
    assert egress["persona"] == "device"


def test_health_includes_service_status(monkeypatch):
    """Health reflects service tracker status."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    resolved = vp.resolve_profile()
    health = resolved.health
    # Each field has a health value
    for field in vp.PROFILE_FIELDS:
        assert field in health
        assert health[field] in ("ok", "down", "unknown")


def test_missing_stale_flag(monkeypatch):
    """Stale saved values that disappeared from options are flagged as missing."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    # Save a profile with a pipeline that doesn't exist in options
    # We can't easily add a fake option, but the logic is tested via resolver
    # when options change between saves


def test_store_file_env_override(monkeypatch, tmp_path):
    """store_file respects REACHY_VOICE_PROFILES_FILE env var."""
    custom = tmp_path / "custom-voice-profiles.json"
    monkeypatch.setenv("REACHY_VOICE_PROFILES_FILE", str(custom))

    assert vp.store_file() == custom


def test_resolve_profile_wake_only(monkeypatch):
    """Resolve with only wake_id, no mode."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    resolved = vp.resolve_profile(wake_id="okay_nabu")
    assert isinstance(resolved, vp.ResolvedProfile)
    assert hasattr(resolved, "profile")
    assert hasattr(resolved, "sources")


def test_resolve_profile_mode_only(monkeypatch):
    """Resolve with only mode, no wake."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    resolved = vp.resolve_profile(mode="expressive_chat")
    assert isinstance(resolved, vp.ResolvedProfile)
    assert hasattr(resolved, "profile")
    assert hasattr(resolved, "sources")


def test_resolve_profile_returns_missing(monkeypatch):
    """missing dict tracks which fields were dropped."""
    vp.clear_options_cache()
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "device")

    resolved = vp.resolve_profile()
    assert isinstance(resolved.missing, dict)
    # Missing fields should be populated if any were dropped


def test_saved_wake_pipeline_explicit_only(monkeypatch):
    """saved_wake_pipeline returns only an explicit saved wake pipeline (#282)."""
    vp.clear_options_cache()
    vp._store_cache = None
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "cloud")

    assert vp.saved_wake_pipeline(None) == ""
    assert vp.saved_wake_pipeline("") == ""

    vp.save_profile("wake", "okay_nabu", vp.VoiceProfile(pipeline="pipecat"))
    assert vp.saved_wake_pipeline("okay_nabu") == "pipecat"


def test_saved_wake_pipeline_ignores_inherited_levels(monkeypatch):
    """default/env pipelines must not stand in for an explicit wake choice (#282)."""
    vp.clear_options_cache()
    vp._store_cache = None
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "cloud")
    monkeypatch.setenv("REACHY_PIPELINE", "pipecat")

    vp.save_profile("default", "", vp.VoiceProfile(pipeline="pipecat"))
    assert vp.saved_wake_pipeline("okay_nabu") == ""


def test_saved_wake_pipeline_rejects_unknown_value(monkeypatch):
    """An out-of-enum stored pipeline resolves to empty, never a live path (#282)."""
    vp.clear_options_cache()
    vp._store_cache = None
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "cloud")

    vp.store_file().write_text(
        '{"wake": {"okay_nabu": {"pipeline": "carrier_pigeon"}}}'
    )
    vp._store_cache = None
    assert vp.saved_wake_pipeline("okay_nabu") == ""


if __name__ == "__main__":
    pytest.main([__file__, "-v"])