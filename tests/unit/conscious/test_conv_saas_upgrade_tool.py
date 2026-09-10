"""Issue #11 — onboard default, SaaS upgrade tool, downgrade, STT/detect deviations.

No real network. No secrets in assertions (env KEY NAMES only).
"""

from __future__ import annotations

import asyncio
import json
import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_saas_upgrade_tool as saas
from reachy_subconscious_expression_app.core.provider_mode import (
    BREEZE_MODEL_HINT,
    DETECT_DEVIATION,
    SARCASTIC_INSTRUCTIONS,
    STT_DEVIATION,
)
from reachy_subconscious_expression_app.tts import engines as tts
from reachy_subconscious_expression_app.tts.engines import (
    NETWORK_INSTRUCTIONS_ENV,
    NETWORK_KEY_ENV,
    NETWORK_MODEL_ENV,
    NETWORK_URL_ENV,
    resolve_instructions,
)


def _ok_probe(url: str, timeout: float = 0.4) -> dict:
    from urllib.parse import urlparse
    raw = (url or "").strip()
    if not raw:
        return {"ok": False, "reason": "empty_url", "look_only": True}
    parsed = urlparse(raw if "://" in raw else "https://" + raw)
    host = parsed.hostname
    if not host:
        return {"ok": False, "reason": "no_host", "look_only": True}
    return {"ok": True, "host": host, "port": 443, "look_only": True}


def _fail_probe(url: str, timeout: float = 0.4) -> dict:
    return {
        "ok": False,
        "host": "example.invalid",
        "reason": "ConnectionRefusedError",
        "look_only": True,
    }


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_PROVIDER_MODE_FILE", str(tmp_path / "provider-mode.json"))
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "tts-engine.txt")
    for k in (
        NETWORK_URL_ENV, NETWORK_KEY_ENV, NETWORK_MODEL_ENV, NETWORK_INSTRUCTIONS_ENV,
        "REACHY_TTS_ENGINE", "CONVERSATION_BACKEND", "BACKEND_PROVIDER",
        "OPENAI_BASE_URL", "OPENAI_API_BASE", "OPENAI_API_KEY",
    ):
        monkeypatch.delenv(k, raising=False)
    return tmp_path


def test_default_mode_is_onboard():
    out = saas.provider_status()
    assert out["mode"] == "onboard"
    for name in ("llm", "tts", "stt", "detect"):
        assert out["features"][name]["mode"] == "onboard"
    assert out["llm_backend"] == "huggingface"


def test_upgrade_with_network_tts_flips_tts_and_sarcastic(tmp_path, monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    out = saas.upgrade_to_saas(probe=_ok_probe)
    tts_row = out["features"]["tts"]
    assert tts_row["mode"] == "saas"
    assert tts_row["engine"] == "network"
    assert tts_row["instructions"] == SARCASTIC_INSTRUCTIONS
    assert tts_row["model_hint"] == BREEZE_MODEL_HINT
    assert (tmp_path / "tts-engine.txt").read_text(encoding="utf-8").strip() == "network"
    assert os_env_instructions() == SARCASTIC_INSTRUCTIONS
    # speak-path honors sarcastic instructions
    assert resolve_instructions(None, None) == SARCASTIC_INSTRUCTIONS
    # secrets must not land in the persisted file
    persisted = (tmp_path / "provider-mode.json").read_text(encoding="utf-8")
    assert "sk-test-not-for-git" not in persisted
    assert NETWORK_KEY_ENV not in json.loads(persisted)  # key name as a field is ok-ish; value never
    data = json.loads(persisted)
    assert "key" not in data
    assert data.get("tts_instructions") == SARCASTIC_INSTRUCTIONS


def os_env_instructions() -> str:
    import os
    return os.environ.get(NETWORK_INSTRUCTIONS_ENV) or ""


def test_upgrade_without_network_tts_leaves_onboard_and_reports(monkeypatch):
    monkeypatch.delenv(NETWORK_URL_ENV, raising=False)
    monkeypatch.delenv(NETWORK_KEY_ENV, raising=False)
    out = saas.upgrade_to_saas(probe=_ok_probe)
    tts_row = out["features"]["tts"]
    assert tts_row["mode"] == "onboard"
    assert tts_row["engine"] == "piper"
    assert tts_row["configured"] is False
    assert NETWORK_URL_ENV in tts_row["detail"]
    assert NETWORK_KEY_ENV in tts_row["detail"]
    assert out["status"] == "partial"
    assert out["mode"] == "onboard"


def test_upgrade_unreachable_tts_leaves_onboard(monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    out = saas.upgrade_to_saas(probe=_fail_probe)
    tts_row = out["features"]["tts"]
    assert tts_row["mode"] == "onboard"
    assert tts_row["reachable"] is False
    assert "not reachable" in tts_row["detail"]
    assert "sk-test-not-for-git" not in json.dumps(out)


def test_downgrade_returns_to_onboard(tmp_path, monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-llm-not-for-git")
    up = saas.upgrade_to_saas(probe=_ok_probe)
    assert up["features"]["tts"]["mode"] == "saas"
    down = saas.downgrade_to_onboard()
    assert down["mode"] == "onboard"
    assert down["features"]["tts"]["mode"] == "onboard"
    assert down["features"]["tts"]["engine"] == "piper"
    assert down["features"]["llm"]["backend"] == "huggingface"
    assert (tmp_path / "tts-engine.txt").read_text(encoding="utf-8").strip() == "piper"
    import os
    assert os.environ.get(NETWORK_INSTRUCTIONS_ENV) != SARCASTIC_INSTRUCTIONS
    assert os.environ.get("CONVERSATION_BACKEND") == "huggingface"
    # persisted sarcastic override cleared so speak path falls through
    assert resolve_instructions(None, None) is None


def test_stt_and_detect_remain_onboard_with_deviations(monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-llm-not-for-git")
    out = saas.upgrade_to_saas(probe=_ok_probe)
    assert out["features"]["stt"]["mode"] == "onboard"
    assert out["features"]["stt"]["deviation"] == STT_DEVIATION
    assert out["features"]["detect"]["mode"] == "onboard"
    assert out["features"]["detect"]["deviation"] == DETECT_DEVIATION
    assert out["deviations"]["stt"] == STT_DEVIATION
    assert out["deviations"]["detect"] == DETECT_DEVIATION


def test_llm_upgrade_when_base_url_configured(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-llm-not-for-git")
    out = saas.upgrade_to_saas(probe=_ok_probe)
    llm = out["features"]["llm"]
    assert llm["mode"] == "saas"
    assert llm["backend"] == "openai"
    assert llm["restart_required"] is True
    import os
    assert os.environ.get("CONVERSATION_BACKEND") == "openai"
    assert "sk-llm-not-for-git" not in json.dumps(out)
    assert "LiteLLM catalog was not changed" in llm["detail"]


def test_llm_without_base_url_stays_huggingface(monkeypatch):
    monkeypatch.setenv("CONVERSATION_BACKEND", "openai")
    out = saas.upgrade_to_saas(probe=_ok_probe)
    llm = out["features"]["llm"]
    assert llm["mode"] == "onboard"
    assert llm["backend"] == "huggingface"
    assert "OPENAI_BASE_URL" in llm["detail"]


def test_persisted_instructions_survive_env_clear(tmp_path, monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    saas.upgrade_to_saas(probe=_ok_probe)
    monkeypatch.delenv(NETWORK_INSTRUCTIONS_ENV, raising=False)
    assert resolve_instructions(None, "warm") == SARCASTIC_INSTRUCTIONS


def test_prepare_hf_honors_saas_llm(monkeypatch):
    monkeypatch.setenv("OPENAI_BASE_URL", "https://llm.example.test/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-llm-not-for-git")
    monkeypatch.setenv("CONVERSATION_BACKEND", "huggingface")
    saas.upgrade_to_saas(probe=_ok_probe)
    from reachy_subconscious_expression_app.conscious.conv_manager import (
        prepare_hf_conv_environment,
    )
    prepare_hf_conv_environment()
    import os
    assert os.environ.get("CONVERSATION_BACKEND") == "openai"
    assert os.environ.get("OPENAI_API_KEY") == "sk-llm-not-for-git"
    assert os.environ.get("OPENAI_BASE_URL") == "https://llm.example.test/v1"


def test_look_only_host_check_empty_url():
    out = saas.look_only_host_check("")
    assert out["ok"] is False
    assert out["look_only"] is True


def test_tool_spec_and_call():
    spec = saas.ProviderModeTool().spec()
    assert spec["type"] == "function"
    assert spec["name"] == saas.TOOL_NAME
    assert "upgrade" in spec["parameters"]["properties"]["mode"]["enum"]
    out = asyncio.run(saas.ProviderModeTool()(None, mode="status"))
    assert out["action"] == "status"
    assert out["mode"] == "onboard"


@pytest.fixture
def fake_core(monkeypatch):
    pkg = types.ModuleType("reachy_mini_conversation_app")
    tools_pkg = types.ModuleType("reachy_mini_conversation_app.tools")
    core = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    core.ALL_TOOLS = {"camera": object(), "desk_ping": object()}
    core.ALL_TOOL_SPECS = [{"name": "camera"}, {"name": "desk_ping"}]
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app", pkg)
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.tools", tools_pkg)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", core
    )
    return core


def test_install_adds_and_remove_restores(fake_core):
    original_tools = dict(fake_core.ALL_TOOLS)
    original_specs = list(fake_core.ALL_TOOL_SPECS)
    token = saas.install_saas_upgrade_tool()
    assert token is not None
    assert saas.TOOL_NAME in fake_core.ALL_TOOLS
    saas.remove_saas_upgrade_tool(token)
    assert fake_core.ALL_TOOLS == original_tools
    assert fake_core.ALL_TOOL_SPECS == original_specs


def test_install_returns_none_when_conv_absent(monkeypatch):
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.tools.core_tools", None
    )
    assert saas.install_saas_upgrade_tool() is None


def test_invalid_mode_is_error():
    out = saas.run_provider_mode("nope")
    assert out["status"] == "error"
    assert "upgrade" in out["detail"]


def test_look_only_host_check_does_not_leak_userinfo(monkeypatch):
    def fake_conn(addr, timeout=0.4):
        class _C:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        assert addr[0] == "tts.example.test"
        return _C()

    monkeypatch.setattr(saas.socket, "create_connection", fake_conn)
    out = saas.look_only_host_check(
        "https://user:supersecret@tts.example.test:443/v1"
    )
    blob = json.dumps(out)
    assert out["ok"] is True
    assert out["host"] == "tts.example.test"
    assert out["look_only"] is True
    assert "supersecret" not in blob
    assert "user:" not in blob
    assert "https://" not in blob


def test_existing_network_model_is_not_overwritten(monkeypatch):
    monkeypatch.setenv(NETWORK_URL_ENV, "https://tts.example.test/v1")
    monkeypatch.setenv(NETWORK_KEY_ENV, "sk-test-not-for-git")
    monkeypatch.setenv(NETWORK_MODEL_ENV, "already-set-model")
    out = saas.upgrade_to_saas(probe=_ok_probe)
    tts_row = out["features"]["tts"]
    assert tts_row["mode"] == "saas"
    assert tts_row["model_hint"] == "already-set-model"
    assert tts_row["breeze_hint_applied"] is False
    import os
    assert os.environ.get(NETWORK_MODEL_ENV) == "already-set-model"
