"""M31 — tests for the LLM model catalog + persistence + routes."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.llm import llm_models


def test_curated_catalog_nonempty():
    assert len(llm_models.CURATED_MODELS) > 0


def test_every_curated_entry_has_required_fields():
    for m in llm_models.CURATED_MODELS:
        assert m.id and "/" in m.id   # HF repo-style id
        assert m.label
        assert m.tier in {"fast", "medium", "slow", "reasoning"}
        assert m.latency_ms > 0


def test_every_curated_id_is_unique():
    ids = [m.id for m in llm_models.CURATED_MODELS]
    assert len(ids) == len(set(ids))


def test_default_model_is_in_catalog():
    assert llm_models.is_curated(llm_models.DEFAULT_MODEL_ID)


def test_is_curated_false_for_random_string():
    assert llm_models.is_curated("definitely/not-a-real-model") is False


def test_list_curated_is_json_friendly():
    """Templates use it via tojson; result must be plain-dict serializable."""
    rows = llm_models.list_curated()
    json.dumps(rows)
    assert all(isinstance(r, dict) for r in rows)
    assert all("id" in r and "tier" in r for r in rows)


# ---- hf_token() sk- rejection ---------------------------------------------
# OPENAI_API_KEY (sk- shaped) is LiteLLM-only on this robot. hf_token() is
# the chokepoint every HF-router caller (expression LLM, notifications,
# health, webui test route) resolves through — it must refuse sk- keys the
# same way the realtime backend does, instead of burning a 401 request.


def _fake_home(monkeypatch, tmp_path, token_file_value: str | None = None):
    home = tmp_path / "fake-home"
    if token_file_value is not None:
        d = home / ".cache" / "huggingface"
        d.mkdir(parents=True)
        (d / "token").write_text(token_file_value + "\n")
    monkeypatch.setattr("pathlib.Path.home", lambda: home)
    return home


def test_hf_token_env_accepted(monkeypatch, tmp_path):
    _fake_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "hf_real_token")
    assert llm_models.hf_token() == "hf_real_token"


def test_hf_token_refuses_sk_env_token(monkeypatch, tmp_path):
    """A LiteLLM key copied into HF_TOKEN must not resolve."""
    _fake_home(monkeypatch, tmp_path)
    monkeypatch.setenv("HF_TOKEN", "sk-litellm-copied-into-hf-token")
    assert llm_models.hf_token() is None


def test_hf_token_sk_env_falls_through_to_file(monkeypatch, tmp_path):
    """Bad env token doesn't mask a good hub-cache token."""
    _fake_home(monkeypatch, tmp_path, token_file_value="hf_from_file")
    monkeypatch.setenv("HF_TOKEN", "sk-litellm-copied-into-hf-token")
    assert llm_models.hf_token() == "hf_from_file"


def test_hf_token_refuses_sk_file_token(monkeypatch, tmp_path):
    """A LiteLLM key written into ~/.cache/huggingface/token must not resolve."""
    _fake_home(monkeypatch, tmp_path, token_file_value="sk-litellm-in-hub-cache")
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert llm_models.hf_token() is None


def test_hf_token_plain_file_token_still_accepted(monkeypatch, tmp_path):
    """Non-hf_-prefixed, non-sk- tokens stay accepted (same as realtime)."""
    _fake_home(monkeypatch, tmp_path, token_file_value="legacy-shaped-token")
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert llm_models.hf_token() == "legacy-shaped-token"


def test_hf_token_none_when_nothing_configured(monkeypatch, tmp_path):
    _fake_home(monkeypatch, tmp_path)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert llm_models.hf_token() is None


# ---- persistence ---------------------------------------------------------


def test_read_default_when_no_state(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    out = llm_models.read_current_model(state_path=tmp_path / "no.json")
    assert out == llm_models.DEFAULT_MODEL_ID


def test_write_then_read_roundtrip(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    state = tmp_path / "state.json"
    llm_models.write_current_model("org/my-model", state_path=state)
    assert llm_models.read_current_model(state_path=state) == "org/my-model"


def test_env_overrides_state(tmp_path, monkeypatch):
    state = tmp_path / "state.json"
    llm_models.write_current_model("from-state", state_path=state)
    monkeypatch.setenv("MODEL_NAME", "from-env")
    assert llm_models.read_current_model(state_path=state) == "from-env"


def test_unreadable_state_falls_back_to_default(tmp_path, monkeypatch):
    monkeypatch.delenv("MODEL_NAME", raising=False)
    state = tmp_path / "broken.json"
    state.write_text("{not json")
    assert llm_models.read_current_model(state_path=state) == llm_models.DEFAULT_MODEL_ID


def test_write_creates_parent_dir(tmp_path):
    deep = tmp_path / "a" / "b" / "c" / "state.json"
    llm_models.write_current_model("ok", state_path=deep)
    assert deep.exists()
    data = json.loads(deep.read_text())
    assert data == {"model_id": "ok"}


# ---- routes --------------------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


@pytest.fixture
def isolated_llm_state(monkeypatch, tmp_path):
    monkeypatch.setattr(llm_models, "DEFAULT_STATE_FILE", tmp_path / "llm.json")
    return tmp_path


def test_backends_route_renders_with_catalog(client, isolated_llm_state):
    r = client.get("/backends")
    assert r.status_code == 200
    # At least the default model id is in the rendered HTML
    assert llm_models.DEFAULT_MODEL_ID in r.text
    # Tier labels render
    for tier in ("fast tier", "medium tier", "slow tier", "reasoning tier"):
        assert tier in r.text


def test_set_model_persists_via_route(client, isolated_llm_state):
    r = client.post("/backends/model", data={"model_id": "org/custom-model"})
    assert r.json() == {"ok": True, "model_id": "org/custom-model", "curated": False}
    assert llm_models.read_current_model() == "org/custom-model"


def test_set_curated_model_marked_as_curated(client, isolated_llm_state):
    cur = llm_models.DEFAULT_MODEL_ID
    r = client.post("/backends/model", data={"model_id": cur})
    assert r.json()["curated"] is True


def test_set_empty_model_id_returns_400(client, isolated_llm_state):
    r = client.post("/backends/model", data={"model_id": "   "})
    assert r.status_code == 400


def test_test_route_400_when_no_hf_token(client, isolated_llm_state, monkeypatch, tmp_path):
    """If ~/.cache/huggingface/token doesn't exist, test route should refuse."""
    monkeypatch.delenv("HF_TOKEN", raising=False)
    # Redirect $HOME so the token file lookup misses
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))
    monkeypatch.setattr("pathlib.Path.home", lambda: tmp_path / "fake-home")
    r = client.post("/backends/model/test", data={"model_id": "any/model"})
    assert r.status_code == 400
    assert "no HF token" in r.json()["error"]


# ---- measured-latency overlay (Wave 2) ----------------------------------

def test_classify_tier_thresholds():
    assert llm_models._classify_tier(0) == "fast"
    assert llm_models._classify_tier(1499) == "fast"
    assert llm_models._classify_tier(1500) == "medium"
    assert llm_models._classify_tier(2999) == "medium"
    assert llm_models._classify_tier(3000) == "slow"
    assert llm_models._classify_tier(5999) == "slow"
    assert llm_models._classify_tier(6000) == "reasoning"


def test_read_measured_missing_returns_empty(tmp_path):
    assert llm_models.read_measured_latencies(state_path=tmp_path / "missing.json") == {}


def test_write_then_read_measured_roundtrip(tmp_path):
    p = tmp_path / "m.json"
    tier = llm_models.write_measured_latency("org/x", 2200, state_path=p)
    assert tier == "medium"
    data = llm_models.read_measured_latencies(p)
    assert data["org/x"]["latency_ms"] == 2200
    assert data["org/x"]["tier"] == "medium"
    assert "measured_at" in data["org/x"]


def test_list_curated_with_measurements_overlays(tmp_path):
    p = tmp_path / "m.json"
    target = llm_models.CURATED_MODELS[0].id
    llm_models.write_measured_latency(target, 9999, state_path=p)
    rows = llm_models.list_curated_with_measurements(state_path=p)
    target_row = next(r for r in rows if r["id"] == target)
    other_row = next(r for r in rows if r["id"] != target)
    assert target_row["measured_latency_ms"] == 9999
    assert target_row["measured_tier"] == "reasoning"
    assert "measured_latency_ms" not in other_row


def test_list_curated_with_measurements_handles_unreadable_state(tmp_path):
    p = tmp_path / "broken.json"
    p.write_text("not json {")
    rows = llm_models.list_curated_with_measurements(state_path=p)
    assert len(rows) == len(llm_models.CURATED_MODELS)


def test_test_route_persists_measurement(client, isolated_llm_state, monkeypatch):
    """The /test route, when it succeeds for a curated model, should record latency."""
    # Stub the live HF call by monkeypatching AsyncOpenAI inside the route module
    captured = {"called": False}
    class _FakeResp:
        choices = [type("C", (), {"message": type("M", (), {
            "tool_calls": [type("T",(),{
                "function": type("F",(),{"name":"get_weather","arguments":'{"city":"X"}'})()
            })()],
            "content": None,
        })()})()]

    class _FakeClient:
        def __init__(self, **kw): captured["init"] = kw
        class chat:
            class completions:
                @staticmethod
                async def create(**kw):
                    captured["called"] = True
                    return _FakeResp()
    monkeypatch.setattr("openai.AsyncOpenAI", _FakeClient)

    # Need an HF token file for the route's prerequisite check
    import pathlib, tempfile
    home = pathlib.Path(tempfile.mkdtemp())
    tok = home / ".cache" / "huggingface"
    tok.mkdir(parents=True)
    (tok / "token").write_text("fake-token")
    monkeypatch.setattr("pathlib.Path.home", lambda: home)

    # Also redirect latency state file into the same tmp dir
    monkeypatch.setattr(llm_models, "LATENCY_STATE_FILE",
                        isolated_llm_state / "latency.json")

    target = llm_models.CURATED_MODELS[0].id
    r = client.post("/backends/model/test",
                    data={"model_id": target, "with_tool": "true"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"]
    assert "measured_tier" in body
    # And the latency state file now has an entry for it
    persisted = llm_models.read_measured_latencies(isolated_llm_state / "latency.json")
    assert target in persisted


# ---- analysis endpoint & client (Issue #19) ------------------------------


def _isolate_scope(monkeypatch, tmp_path, scope: str | None = None):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    if scope:
        ps.set_scope(scope)
    return ps, us


def test_analysis_endpoint_lan_fail_closed_without_url(monkeypatch, tmp_path):
    _isolate_scope(monkeypatch, tmp_path, "lan")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_PROXY_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_LLM_URL", raising=False)
    monkeypatch.delenv("LOCAL_LLM_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    ep = llm_models.analysis_endpoint()
    assert ep["is_local"] is True
    assert ep["base_url"] == ""
    assert ep["api_key"] == ""


def test_analysis_endpoint_cloud_openai_default(monkeypatch, tmp_path):
    _isolate_scope(monkeypatch, tmp_path, "cloud")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    ep = llm_models.analysis_endpoint()
    assert ep["is_local"] is True
    assert ep["base_url"] == llm_models.OPENAI_PUBLIC_BASE
    assert ep["api_key"] == "sk-test"
    assert ep["mode"] == "md_json"


def test_analysis_endpoint_local_via_urls_and_overrides(monkeypatch):
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.setenv("LOCAL_LLM_URL", "http://my-local:8000/v1/")
    monkeypatch.setenv("LOCAL_LLM_API_KEY", "custom-key")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "custom-model")

    ep = llm_models.analysis_endpoint()
    assert ep["is_local"] is True
    assert ep["base_url"] == "http://my-local:8000/v1"  # rstrip("/")
    assert ep["api_key"] == "custom-key"
    assert ep["model"] == "custom-model"
    assert ep["mode"] == "md_json"


def test_analysis_endpoint_cloud(monkeypatch, tmp_path):
    _isolate_scope(monkeypatch, tmp_path, "cloud")
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_test_token")
    monkeypatch.delenv("EXPRESS_HF_MODEL", raising=False)

    ep = llm_models.analysis_endpoint()
    assert ep["is_local"] is False
    assert ep["base_url"] == llm_models.hf_router_base_url()
    assert ep["api_key"] == "hf_test_token"
    assert ep["model"] == llm_models.EXPRESSION_DEFAULT_MODEL_ID
    assert ep["mode"] == "tools"


def test_analysis_client_local_md_json(monkeypatch, tmp_path):
    _isolate_scope(monkeypatch, tmp_path, "lan")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://llm.example:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_API_KEY", "sk-local")

    captured = {}

    class _FakeOpenAI:
        def __init__(self, base_url, api_key, timeout):
            captured["base_url"] = base_url
            captured["api_key"] = api_key
            captured["timeout"] = timeout

    class _FakeInstructor:
        @staticmethod
        def from_openai(client, mode):
            captured["client"] = client
            captured["mode"] = mode
            return "instructor_client"

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)
    import instructor
    monkeypatch.setattr("instructor.from_openai", _FakeInstructor.from_openai)

    client, chosen_model = llm_models.analysis_client(model="override-model", timeout_s=15.0)
    assert client == "instructor_client"
    assert chosen_model == "override-model"
    assert captured["mode"] == instructor.Mode.MD_JSON
    assert captured["base_url"] == "http://llm.example:8000/v1"
    assert captured["api_key"] == "sk-local"
    assert captured["timeout"] == 15.0


def test_analysis_client_cloud_tools(monkeypatch, tmp_path):
    _isolate_scope(monkeypatch, tmp_path, "cloud")
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_test_token")

    captured = {}

    class _FakeOpenAI:
        def __init__(self, base_url, api_key, timeout):
            captured["base_url"] = base_url
            captured["api_key"] = api_key
            captured["timeout"] = timeout

    class _FakeInstructor:
        @staticmethod
        def from_openai(client, mode):
            captured["client"] = client
            captured["mode"] = mode
            return "instructor_client"

    monkeypatch.setattr("openai.OpenAI", _FakeOpenAI)
    import instructor
    monkeypatch.setattr("instructor.from_openai", _FakeInstructor.from_openai)

    client, chosen_model = llm_models.analysis_client()
    assert client == "instructor_client"
    assert chosen_model == llm_models.EXPRESSION_DEFAULT_MODEL_ID
    assert captured["mode"] == instructor.Mode.TOOLS


def test_analysis_client_cloud_no_token_raises(monkeypatch, tmp_path):
    monkeypatch.delenv("CONVERSATION_BACKEND", raising=False)
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("HF_TOKEN", raising=False)
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    monkeypatch.setattr("pathlib.Path.home", lambda: fake_home)

    with pytest.raises(ValueError, match="No API key available"):
        llm_models.analysis_client()


def test_analysis_client_fail_closed_empty_url_raises(monkeypatch, tmp_path):
    """LAN scope + key but no URL must not construct OpenAI(base_url='')."""
    _isolate_scope(monkeypatch, tmp_path, "lan")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.delenv("LOCAL_LLM_URL", raising=False)
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_PROXY_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_LLM_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")

    def _boom(*_a, **_k):
        raise AssertionError("OpenAI client must not be built when fail-closed")

    monkeypatch.setattr("openai.OpenAI", _boom)
    with pytest.raises(ValueError, match="No LLM base URL configured"):
        llm_models.analysis_client()
