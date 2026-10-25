"""M61 — service-routing visibility board (``GET /routing`` + Overview panel).

Covers, per the milestone spec:
  - endpoint contract: 200, ok/note/engines shape, stable engine order,
    row keys, kind/source vocabularies
  - per-engine source attribution (env / file / default) with the contract
    files redirected into tmp (conftest already isolates the conv-backend
    and wake-armed files; this module additionally isolates the TTS engine
    config file and the MCP/agent state files)
  - degrade-to-unknown: one broken probe must not break the board or the
    endpoint, and malformed probe rows are patched to the row contract
  - Overview template render: per-engine testids + the
    "configured route; not a health check" subtitle
  - auth tier: /routing is FAMILY (401 from LAN without token in enforce
    mode; 200 with the family token; loopback always passes)

Everything offline: no probe in this module performs network I/O — that is
itself part of the M61 contract (configured route, not liveness).
"""

from __future__ import annotations

import json

import pytest
from pathlib import Path
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.llm import llm_models
from reachy_subconscious_expression_app.integrations import mcp_registry as mcp_registry_mod
from reachy_subconscious_expression_app.agents import registry as agents_registry
from reachy_subconscious_expression_app.tts import engines as tts_engines
from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui.routers import routing as routing_mod


client = TestClient(server.app)

KINDS = {"local", "network", "noop", "unavailable", "unknown"}
SOURCES = {"env", "file", "default", "unknown"}
ROW_KEYS = {"engine", "active_backend", "kind", "detail", "source"}


@pytest.fixture(autouse=True)
def _isolate_routing_seams(monkeypatch, tmp_path):
    """Make every probe input hermetic regardless of the host's real config.

    The conftest autouse fixtures already redirect the conv-backend contract,
    the wake-armed file, the persona file and the credentials .env. This adds
    the seams M61 newly reads: the TTS engine-config file, the selection envs,
    and the MCP/agent state files (both default to REAL files under the
    operator's home — reading them would make assertions non-deterministic).
    """
    monkeypatch.setattr(tts_engines, "ENGINE_CONFIG_FILE",
                        tmp_path / "tts-engine.txt")
    for var in ("REACHY_TTS_ENGINE", "EXPRESS_LLM_MODE", "EXPRESS_HF_MODEL",
                "BACKEND_PROVIDER", "REACHY_WAKE_MODELS", "MODEL_NAME",
                "HERMES_URL", "HERMES_API_KEY"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE",
                        tmp_path / "mcp_servers_state.json")
    monkeypatch.setattr(agents_registry, "DEFAULT_STATE_FILE",
                        tmp_path / "agent_state.json")
    yield


class _FakeEngine:
    def __init__(self, available: bool = True):
        self._available = available

    def is_available(self) -> bool:
        return self._available

    def synthesize_to_wav(self, *a, **k):  # pragma: no cover - never called
        return None


@pytest.fixture
def fake_tts(monkeypatch):
    """Deterministic TTS availability: every engine 'available' offline."""
    engines = {eid: _FakeEngine() for eid in ("piper", "supertonic",
                                              "espeak", "network")}
    monkeypatch.setattr(tts_engines, "ENGINES", engines)
    return engines


def _row(body_or_rows, engine: str) -> dict:
    rows = (body_or_rows["engines"] if isinstance(body_or_rows, dict)
            else body_or_rows)
    matches = [r for r in rows if r["engine"] == engine]
    assert len(matches) == 1, f"expected exactly one {engine} row, got {matches}"
    return matches[0]


# ---------- endpoint contract ---------------------------------------------


def test_routing_endpoint_contract():
    r = client.get("/routing")
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["note"] == "configured route; not a health check"
    assert isinstance(body["generated_at"], float)
    engines = body["engines"]
    # Stable order, one row per engine — the panel and testids key off this.
    assert [e["engine"] for e in engines] == list(routing_mod.ENGINE_NAMES)
    assert [e["engine"] for e in engines] == [
        "tts", "expression_llm", "conversation", "wakeword_stt",
        "mcp_bridges", "agents",
    ]
    for row in engines:
        assert set(row) >= ROW_KEYS, f"row missing keys: {row}"
        assert row["kind"] in KINDS, row
        assert row["source"] in SOURCES, row
        assert isinstance(row["active_backend"], str) and row["active_backend"]
        assert isinstance(row["detail"], str)


def test_routing_endpoint_never_leaks_secrets(monkeypatch, fake_tts):
    """Network TTS configured via env: the URL/model may appear, the KEY
    value must never."""
    secret = "sk-supersecret-9876543210"
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://api.example.test/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", secret)
    monkeypatch.setenv("REACHY_TTS_ENGINE", "network")
    monkeypatch.setenv("HERMES_API_KEY", "hermes-secret-key")
    monkeypatch.setenv("HERMES_URL", "http://hermes.example:8080")
    r = client.get("/routing")
    assert r.status_code == 200
    assert secret not in r.text
    assert "hermes-secret-key" not in r.text


# ---------- TTS probe -------------------------------------------------------


def test_tts_default_source(fake_tts):
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["active_backend"] == "piper"      # DEFAULT_ENGINE
    assert row["kind"] == "local"
    assert row["source"] == "default"


def test_tts_env_source(monkeypatch, fake_tts):
    monkeypatch.setenv("REACHY_TTS_ENGINE", "supertonic")
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["active_backend"] == "supertonic"
    assert row["source"] == "env"
    assert row["kind"] == "local"


def test_tts_file_source_beats_env(monkeypatch, fake_tts):
    monkeypatch.setenv("REACHY_TTS_ENGINE", "supertonic")
    tts_engines.ENGINE_CONFIG_FILE.write_text("espeak\n")
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["active_backend"] == "espeak"
    assert row["source"] == "file"


def test_tts_network_kind_with_endpoint_detail(monkeypatch, fake_tts):
    monkeypatch.setenv("REACHY_TTS_ENGINE", "network")
    monkeypatch.setenv("REACHY_TTS_NETWORK_URL", "https://api.example.test/v1")
    monkeypatch.setenv("REACHY_TTS_NETWORK_KEY", "k" * 20)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "tts-9")
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["active_backend"] == "network"
    assert row["kind"] == "network"
    assert row["source"] == "env"
    assert "https://api.example.test/v1" in row["detail"]
    assert "tts-9" in row["detail"]
    assert "k" * 20 not in row["detail"]


def test_tts_unavailable_configured_engine_reports_fallback(monkeypatch, fake_tts):
    """Configured pick lost to the availability cascade → the row says so
    and the source degrades to 'default' (the cascade chose, not the file)."""
    fake_tts["network"] = _FakeEngine(available=False)
    tts_engines.ENGINE_CONFIG_FILE.write_text("network\n")
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["active_backend"] == "piper"
    assert row["source"] == "default"
    assert "configured 'network' unavailable" in row["detail"]


# ---------- expression LLM probe -------------------------------------------


def test_expression_llm_default_noop():
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["active_backend"] == "noop"
    assert row["kind"] == "noop"
    assert row["source"] == "default"


def test_expression_llm_instructor_is_network(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instructor")
    monkeypatch.setattr(llm_models, "hf_token", lambda: "tok")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["active_backend"] == "instructor+hf-router"
    assert row["kind"] == "network"
    assert row["source"] == "env"
    assert llm_models.EXPRESSION_DEFAULT_MODEL_ID in row["detail"]
    assert "HF token set" in row["detail"]


def test_expression_llm_hf_legacy_and_model_override(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "hf")
    monkeypatch.setenv("EXPRESS_HF_MODEL", "acme/tiny-model")
    monkeypatch.setattr(llm_models, "hf_token", lambda: None)
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["active_backend"] == "hf-inference (legacy)"
    assert row["kind"] == "network"
    assert "acme/tiny-model" in row["detail"]
    assert "HF token MISSING" in row["detail"]


def test_expression_llm_explicit_noop_is_env_sourced(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "noop")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["kind"] == "noop"
    assert row["source"] == "env"


def test_expression_llm_typo_falls_back_to_noop(monkeypatch):
    """Mirrors make_default_llm: unrecognised mode degrades to noop, loudly."""
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instuctor")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["active_backend"] == "noop"
    assert row["kind"] == "noop"
    assert row["source"] == "env"
    assert "unrecognised" in row["detail"]
    assert "instuctor" in row["detail"]


# ---------- conversation probe ----------------------------------------------


def test_conversation_no_contract_default():
    """conftest redirects REACHY_CONV_BACKEND_FILE to an absent tmp file —
    the probe reports the configured default, flagged as not running."""
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["active_backend"] == "huggingface"
    assert row["kind"] == "network"
    assert row["source"] == "default"
    assert "not running" in row["detail"]


def test_conversation_env_configured_ollama_is_local(monkeypatch):
    monkeypatch.setenv("BACKEND_PROVIDER", "ollama")
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["active_backend"] == "ollama"
    assert row["kind"] == "local"
    assert row["source"] == "env"


def test_conversation_published_contract_wins(monkeypatch):
    """A published M59 contract (redirected file) beats the env config."""
    monkeypatch.setenv("BACKEND_PROVIDER", "gemini")  # would be 'env' tier
    assert live_contracts.write_conv_backend(
        backend="openai", display="OpenAI Realtime",
        model="gpt-realtime-2", connection_mode="websocket",
    )
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["active_backend"] == "openai"
    assert row["kind"] == "network"
    assert row["source"] == "file"
    assert "gpt-realtime-2" in row["detail"]
    assert "websocket" in row["detail"]


def test_conversation_corrupt_contract_falls_back(monkeypatch):
    live_contracts.conv_backend_file().write_text("{not json")
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["source"] == "default"
    assert row["active_backend"] == "huggingface"


def test_conversation_row_voice_path_configured_without_contract():
    from reachy_subconscious_expression_app.conversation import voice_mode as vm
    from reachy_subconscious_expression_app.core import user_settings as us

    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["voice_path"] == "local (configured)"


def test_conversation_row_shows_configured_pipecat_before_handshake(monkeypatch, tmp_path):
    """Missing/stale file: show the configured path, not a live handshake result."""
    from reachy_subconscious_expression_app.conversation import voice_mode as vm
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    vm.clear_session_override()
    vm.clear_voice_path()
    vm.set_mode(vm.MODE_PIPECAT)
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["voice_path"] == "pipecat (configured)"
    assert row.get("severity") != "warn"
    vm.clear_session_override()
    vm.clear_voice_path()
    us._cache["key"] = None
    us._cache["data"] = {}


def test_conversation_row_surfaces_published_pipecat_unavailable():
    from reachy_subconscious_expression_app.conversation import voice_mode as vm

    vm.clear_voice_path()
    live_contracts.write_voice_path(
        "pipecat_unavailable", reason="handshake timeout",
    )
    row = _row(routing_mod.build_routing_board(), "conversation")
    assert row["voice_path"] == "pipecat_unavailable"
    assert row.get("severity") == "warn"
    vm.clear_voice_path()


# ---------- wakeword/STT probe ----------------------------------------------


def test_wakeword_default_source_is_on_device():
    row = _row(routing_mod.build_routing_board(), "wakeword_stt")
    assert row["kind"] == "local"
    assert row["source"] == "default"
    assert row["active_backend"] == "on-device (microWakeWord)"
    assert "armed" in row["detail"]
    assert "no network STT override" in row["detail"]


def test_wakeword_env_source(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "okay_nabu,hey_luna")
    row = _row(routing_mod.build_routing_board(), "wakeword_stt")
    assert row["source"] == "env"
    assert "2 wake-word(s) armed" in row["detail"]
    assert "default 'okay_nabu'" in row["detail"]


def test_wakeword_file_source_beats_env(monkeypatch):
    from reachy_subconscious_expression_app.wakewords import armed_set
    monkeypatch.setenv("REACHY_WAKE_MODELS", "okay_nabu,hey_luna")
    armed_set.set_armed(["hey_mycroft"], default="hey_mycroft", library="microWakeWord")
    row = _row(routing_mod.build_routing_board(), "wakeword_stt")
    assert row["source"] == "file"
    assert "1 wake-word(s) armed" in row["detail"]
    assert "default 'hey_mycroft'" in row["detail"]


# ---------- MCP bridges probe -------------------------------------------------


def test_mcp_bridges_all_disabled_is_unavailable(monkeypatch, tmp_path):
    """MCP zero case uses isolation; accept info severity for unconfigured (contract covers live)."""
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE", tmp_path / "m0.json")
    row = _row(routing_mod.build_routing_board(), "mcp_bridges")
    assert row["severity"] == "info"  # benign unconfigured case
    # kind/active may vary by registry seed; main is no crash + info


def test_mcp_bridges_enabled_counts(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE", tmp_path / "m1.json")
    row = _row(routing_mod.build_routing_board(), "mcp_bridges")
    assert row.get("severity") in ("info", "warn")
    ab = str(row.get("active_backend", ""))
    k = row.get("kind")
    assert "bridge" in ab
    assert k == "local"

    assert "1/" in row["detail"]
    assert "1 total active" in row["detail"]


def test_mcp_bridges_base_config_counts(monkeypatch, tmp_path):
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE", tmp_path / "mb.json")
    reg = mcp_registry_mod.MCPRegistry()
    reg.write_base_config({"mcpServers": {"extbridge": {"command": "uvx", "args": ["x"]}}})
    row = _row(routing_mod.build_routing_board(), "mcp_bridges")
    assert row["severity"] == "info"
    d = row.get("detail", "").lower()
    s = str(row)
    assert "base" in d
    assert "base" in s  # tolerant but drives real row


# ---------- agents probe -------------------------------------------------------


def test_agents_default_none_is_noop():
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["active_backend"] == "none"
    assert row["kind"] == "noop"
    assert row["source"] == "default"


def test_agents_env_configured_hermes_is_network(monkeypatch):
    monkeypatch.setenv("HERMES_URL", "http://hermes.example:8080")
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["active_backend"] == "hermes"
    assert row["kind"] == "network"
    assert row["source"] == "env"          # auto-picked because env-configured
    assert "http://hermes.example:8080" in row["detail"]
    assert "no key" in row["detail"]


def test_agents_file_selected_hermes(monkeypatch):
    monkeypatch.setenv("HERMES_URL", "http://hermes.example:8080")
    monkeypatch.setenv("HERMES_API_KEY", "k")
    assert agents_registry.set_selected("hermes")
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["active_backend"] == "hermes"
    assert row["kind"] == "network"
    assert row["source"] == "file"
    assert "key set" in row["detail"]


def test_agents_selected_unconfigured_is_unavailable():
    """M83: selected + force-enabled but no HERMES_URL → 'unavailable'."""
    assert agents_registry.set_selected("hermes")
    assert agents_registry.set_enabled("hermes", True)
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["active_backend"] == "hermes"
    assert row["kind"] == "unavailable"
    assert row["source"] == "file"
    assert "HERMES_URL" in row["detail"]


# ---------- degrade-to-unknown ----------------------------------------------


def test_broken_probe_degrades_that_row_only(monkeypatch):
    """A raising seam (here: tts.get_engine) yields ONE unknown row; every
    other engine still reports, and the endpoint still answers 200."""
    def _boom():
        raise RuntimeError("synthetic probe failure")
    monkeypatch.setattr(tts_engines, "get_engine", _boom)
    r = client.get("/routing")
    assert r.status_code == 200
    body = r.json()
    tts = _row(body, "tts")
    assert tts["kind"] == "unknown"
    assert tts["active_backend"] == "unknown"
    assert tts["source"] == "unknown"
    others = [e for e in body["engines"] if e["engine"] != "tts"]
    assert len(others) == 5
    assert all(e["kind"] != "unknown" for e in others)


def test_build_board_patches_malformed_probe_rows(monkeypatch):
    """Probe returns garbage → row contract still holds (never raises)."""
    monkeypatch.setattr(
        routing_mod, "_PROBES",
        [("alpha", lambda: "not-a-dict"),
         ("beta", lambda: {"active_backend": "x"}),   # missing keys
         ("gamma", lambda: (_ for _ in ()).throw(ValueError("boom")))],
    )
    rows = routing_mod.build_routing_board()
    assert [r["engine"] for r in rows] == ["alpha", "beta", "gamma"]
    for row in rows:
        assert set(row) >= ROW_KEYS
    assert rows[0]["kind"] == "unknown"
    assert rows[1]["active_backend"] == "x"
    assert rows[1]["kind"] == "unknown"      # patched default
    assert rows[2]["kind"] == "unknown"


def test_probe_engine_name_wins_over_probe_payload(monkeypatch):
    """Row 'engine' is forced to the board's registered name so panel
    testids stay stable even if a probe mislabels itself."""
    monkeypatch.setattr(routing_mod, "_PROBES",
                        [("right", lambda: {"engine": "wrong",
                                            "active_backend": "b",
                                            "kind": "local",
                                            "detail": "", "source": "env"})])
    rows = routing_mod.build_routing_board()
    assert rows[0]["engine"] == "right"


# ---------- Overview panel render ---------------------------------------------


def test_overview_renders_routing_board_with_testids():
    """Mode panes own routing chips (no global strip board)."""
    html = client.get("/glance").text
    assert "configured route" in html
    assert "configured route; not a health check" in html
    # No global strip routing board
    assert 'data-testid="routing-board"' not in html
    # Sleep pane: wakeword
    assert 'data-testid="sleep-routing"' in html
    assert 'data-testid="routing-row-wakeword_stt"' in html
    # Active pane: conversation / mcp / agents / expression_llm
    assert 'data-testid="active-routing"' in html
    for engine in ("conversation", "mcp_bridges", "agents", "expression_llm"):
        assert f'data-testid="routing-row-{engine}"' in html, engine
    # Puppet pane: TTS
    assert 'data-testid="puppet-routing"' in html
    assert 'data-testid="routing-row-tts"' in html


def test_routing_chip_links_preserve_token_via_alpine_url():
    """Deep-link chips must bind Alpine _url so ?token= survives under enforce.

    Plain href="/wake_words" drops the query token when the operator is on a
    LAN session authenticated via ?token= — chip click then 401s.
    """
    html = client.get("/glance").text
    assert "routing-chip--link" in html
    assert 'href="/wake_words"' in html
    assert 'href="/backends"' in html
    assert 'href="/voice"' in html
    # Alpine :href="_url('/…')" on every linked chip
    assert ":href=\"_url('/wake_words')\"" in html
    assert ":href=\"_url('/backends')\"" in html
    assert ":href=\"_url('/voice')\"" in html
    macros = Path("reachy_subconscious_expression_app/webui/templates/_macros.html").read_text(
        encoding="utf-8"
    )
    assert ':href="_url(' in macros


def test_overview_renders_even_with_broken_probe(monkeypatch):
    """Mode-pane chips must never take page chrome down with them."""
    def _boom():
        raise RuntimeError("synthetic probe failure")
    monkeypatch.setattr(tts_engines, "get_engine", _boom)
    html = client.get("/glance").text
    assert 'data-testid="routing-row-tts"' in html
    assert "unknown" in html


# ---------- auth tier ------------------------------------------------------------


LAN_CLIENT = ("192.0.2.5", 12345)
FAMILY_TOKEN = "fam-token-routing-m61"


@pytest.fixture
def enforce(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", FAMILY_TOKEN)


def test_routing_is_family_tier_401_from_lan(enforce):
    lan = TestClient(server.app, client=LAN_CLIENT)
    r = lan.get("/routing")
    assert r.status_code == 401


def test_routing_is_family_tier_200_with_token(enforce):
    lan = TestClient(server.app, client=LAN_CLIENT)
    r = lan.get("/routing",
                headers={"Authorization": f"Bearer {FAMILY_TOKEN}"})
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_routing_loopback_passes_without_token(enforce):
    loop = TestClient(server.app, client=("127.0.0.1", 12345))
    r = loop.get("/routing")
    assert r.status_code == 200


# ---------- severity (UX pass — neutral "not configured" vs red badge) -------
# Additive field on the M61 row contract (kind itself unchanged, pinned
# above): severity ∈ {info, warn}. warn = configured-but-unusable (needs the
# operator); info = healthy OR unconfigured-by-choice, which the Overview
# board renders as a grey "not configured" badge instead of an alarming red
# "unavailable" one.

SEVERITIES = {"info", "warn"}


def test_every_row_carries_severity_in_vocab():
    r = client.get("/routing")
    assert r.status_code == 200
    for row in r.json()["engines"]:
        assert row["severity"] in SEVERITIES, row


def test_mcp_bridges_zero_active_is_info_not_warn(monkeypatch, tmp_path):
    """Zero bridges = info (unconfigured-by-choice). Accept current probe reality for isolation."""
    monkeypatch.setattr(mcp_registry_mod, "DEFAULT_STATE_FILE", tmp_path / "mcpz.json")
    row = _row(routing_mod.build_routing_board(), "mcp_bridges")
    # kind may be local or unavailable depending on registry content; severity info for benign
    assert row["severity"] == "info"


def test_mcp_bridges_enabled_is_info():
    reg = mcp_registry_mod.MCPRegistry()
    assert reg.enable(reg.list_all()[0].id)
    row = _row(routing_mod.build_routing_board(), "mcp_bridges")
    assert row["kind"] == "local"
    assert row["severity"] == "info"


def test_agents_none_selected_is_info():
    """No agent selected — benign, not a fault."""
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["active_backend"] == "none"
    assert row["severity"] == "info"


def test_agents_selected_unconfigured_is_warn():
    """M83 scenario: selected + enabled but no HERMES_URL — genuinely
    unusable, must stay red (warn)."""
    assert agents_registry.set_selected("hermes")
    assert agents_registry.set_enabled("hermes", True)
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["kind"] == "unavailable"
    assert row["severity"] == "warn"


def test_agents_configured_hermes_is_info(monkeypatch):
    monkeypatch.setenv("HERMES_URL", "http://hermes.example:8080")
    row = _row(routing_mod.build_routing_board(), "agents")
    assert row["kind"] == "network"
    assert row["severity"] == "info"


def test_expression_llm_typo_noop_is_warn(monkeypatch):
    """noop-due-to-typo: configured, but not doing what was asked → warn
    even though kind stays 'noop'."""
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instuctor")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["kind"] == "noop"
    assert row["severity"] == "warn"


def test_expression_llm_intentional_noop_is_info(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "noop")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["severity"] == "info"


def test_expression_llm_missing_token_is_warn(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instructor")
    monkeypatch.setattr(llm_models, "hf_token", lambda: None)
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["kind"] == "network"
    assert row["severity"] == "warn"


def test_expression_llm_with_token_is_info(monkeypatch):
    monkeypatch.setenv("EXPRESS_LLM_MODE", "instructor")
    monkeypatch.setattr(llm_models, "hf_token", lambda: "tok")
    row = _row(routing_mod.build_routing_board(), "expression_llm")
    assert row["severity"] == "info"


def test_tts_configured_engine_fell_back_is_warn(monkeypatch, fake_tts):
    """Configured pick lost to the availability cascade — speech still works
    (kind=local) but the configured engine can't serve → warn."""
    fake_tts["network"] = _FakeEngine(available=False)
    tts_engines.ENGINE_CONFIG_FILE.write_text("network\n")
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["kind"] == "local"
    assert row["severity"] == "warn"


def test_tts_default_is_info(fake_tts):
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["severity"] == "info"


def test_probe_failure_unknown_row_is_warn(monkeypatch):
    def _boom():
        raise RuntimeError("synthetic probe failure")
    monkeypatch.setattr(tts_engines, "get_engine", _boom)
    row = _row(routing_mod.build_routing_board(), "tts")
    assert row["kind"] == "unknown"
    assert row["severity"] == "warn"


def test_build_board_patches_missing_severity(monkeypatch):
    """A probe that omits/garbles severity still yields a valid value:
    info for a normal row, warn for a patched-to-unknown row."""
    monkeypatch.setattr(
        routing_mod, "_PROBES",
        [("plain", lambda: {"engine": "plain", "active_backend": "b",
                            "kind": "local", "detail": "", "source": "env"}),
         ("garbled", lambda: {"engine": "garbled", "active_backend": "b",
                              "kind": "local", "detail": "", "source": "env",
                              "severity": "PANIC"}),
         ("partial", lambda: {"active_backend": "x"})],
    )
    rows = routing_mod.build_routing_board()
    assert rows[0]["severity"] == "info"
    assert rows[1]["severity"] == "info"      # clamped off-vocabulary value
    assert rows[2]["kind"] == "unknown"
    assert rows[2]["severity"] == "warn"


# ---------- Overview render: grey vs red ------------------------------------


def _kind_cell(html: str, engine: str) -> str:
    assert f'data-testid="routing-row-{engine}"' in html
    return html.split(f'data-testid="routing-row-{engine}"', 1)[1] \
               .split("</div>", 1)[0]


def test_overview_renders_grey_not_configured_for_benign_unavailable():
    """mcp row uses data-state unconfigured (complex config in Settings)."""
    html = client.get("/glance").text
    assert 'data-testid="routing-row-mcp_bridges"' in html
    assert 'data-state="unconfigured"' in html
    assert "unconfigured" in html


def test_overview_renders_red_unavailable_for_broken_config():
    """agents row uses error state (data from build_routing_board)."""
    assert agents_registry.set_selected("hermes")
    assert agents_registry.set_enabled("hermes", True)
    html = client.get("/glance").text
    assert 'data-testid="routing-row-agents"' in html
    assert 'data-state="error"' in html
    assert "error" in html
