"""Issue #11 — persisted provider-mode defaults (no secrets)."""

from __future__ import annotations

from reachy_subconscious_expression_app.core import provider_mode as pm


def test_default_mode_is_onboard(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_PROVIDER_MODE_FILE", str(tmp_path / "provider-mode.json"))
    state = pm.load()
    assert state["mode"] == "onboard"
    for name in pm.FEATURES:
        assert state["features"][name]["mode"] == "onboard"
    assert state["llm_backend"] == "huggingface"
    assert state["tts_instructions"] is None


def test_save_round_trip_and_strips_forbidden_keys(tmp_path, monkeypatch):
    path = tmp_path / "provider-mode.json"
    monkeypatch.setenv("REACHY_PROVIDER_MODE_FILE", str(path))
    state = pm.default_state()
    state["api_key"] = "sk-should-never-be-written"
    state["features"]["tts"]["key"] = "also-secret"
    written = pm.save(state)
    assert "api_key" not in written
    raw = path.read_text(encoding="utf-8")
    assert "sk-should-never-be-written" not in raw
    assert "also-secret" not in raw
    loaded = pm.load()
    assert loaded["mode"] == "onboard"
    assert "api_key" not in loaded


def test_desired_llm_backend_none_until_saas(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_PROVIDER_MODE_FILE", str(tmp_path / "provider-mode.json"))
    assert pm.desired_llm_backend() is None
    assert pm.llm_saas_desired() is False
    state = pm.default_state()
    state["features"]["llm"] = {"mode": "saas", "backend": "openai"}
    state["llm_backend"] = "openai"
    pm.save(state)
    assert pm.desired_llm_backend() == "openai"
    assert pm.llm_saas_desired() is True


def test_compute_overall_ignores_stt_detect_deviations():
    features = {
        "tts": {"mode": "saas"},
        "llm": {"mode": "saas"},
        "stt": {"mode": "onboard", "deviation": pm.STT_DEVIATION},
        "detect": {"mode": "onboard", "deviation": pm.DETECT_DEVIATION},
    }
    assert pm.compute_overall(features) == "saas"
    features["llm"] = {"mode": "onboard"}
    assert pm.compute_overall(features) == "mixed"
    features["tts"] = {"mode": "onboard"}
    assert pm.compute_overall(features) == "onboard"
