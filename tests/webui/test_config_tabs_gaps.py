"""Gap coverage for routers/config_tabs.py — the M31 model probe routes
(live-LLM bodies, here fully mocked) and the voice select/preview pair.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.llm import llm_models


@pytest.fixture
def client():
    return TestClient(server.app)


def _fake_async_openai(monkeypatch, message=None, exc=None):
    """Patch openai.AsyncOpenAI; create() returns `message` or raises `exc`."""
    captured = {}

    class _FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            captured.setdefault("create_calls", []).append(kwargs)
            if exc is not None:
                raise exc
            return SimpleNamespace(choices=[SimpleNamespace(message=message)])

    import openai
    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeClient)
    return captured


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setattr(llm_models, "hf_token", lambda: "hf_test_token")


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.setattr(llm_models, "hf_token", lambda: None)


# ---- POST /backends/model/test -----------------------------------------------


def test_model_test_400_without_token(client, no_token):
    r = client.post("/backends/model/test", data={"model_id": "x/y"})
    assert r.status_code == 400
    assert "huggingface-cli login" in r.json()["hint"]


def test_model_test_happy_path_with_tool_call(client, with_token, monkeypatch):
    msg = SimpleNamespace(
        content=None,
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="get_weather", arguments='{"city": "Paris"}'))],
    )
    captured = _fake_async_openai(monkeypatch, message=msg)
    tiers = {}
    monkeypatch.setattr(llm_models, "is_curated", lambda mid: True)
    monkeypatch.setattr(llm_models, "write_measured_latency",
                        lambda mid, ms: tiers.setdefault(mid, "fast") or "fast")

    r = client.post("/backends/model/test",
                    data={"model_id": "org/model", "with_tool": "true"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["tool_called"] is True
    assert body["tool_name"] == "get_weather"
    assert body["measured_tier"] == "fast"      # curated → latency persisted
    assert "org/model" in tiers
    # The probe sent tools + auto tool_choice.
    ck = captured["create_calls"][0]
    assert ck["tool_choice"] == "auto"
    assert ck["tools"][0]["function"]["name"] == "get_weather"


def test_model_test_without_tool_skips_tools_kwarg(client, with_token, monkeypatch):
    msg = SimpleNamespace(content="OK", tool_calls=None)
    captured = _fake_async_openai(monkeypatch, message=msg)
    monkeypatch.setattr(llm_models, "is_curated", lambda mid: False)

    r = client.post("/backends/model/test",
                    data={"model_id": "org/model", "with_tool": "false"})
    assert r.status_code == 200
    body = r.json()
    assert body["tool_called"] is False
    assert body["reply_text"] == "OK"
    assert "measured_tier" not in body          # non-curated → no persist
    assert "tools" not in captured["create_calls"][0]


def test_model_test_upstream_error_is_502_with_type_name(client, with_token, monkeypatch):
    _fake_async_openai(monkeypatch, exc=ValueError("model gone"))
    r = client.post("/backends/model/test", data={"model_id": "org/model"})
    assert r.status_code == 502
    assert r.json()["error"].startswith("ValueError:")


def test_model_test_timeout_is_504(client, with_token, monkeypatch):
    import asyncio

    msg = SimpleNamespace(content="OK", tool_calls=None)
    _fake_async_openai(monkeypatch, message=msg)

    async def fake_wait_for(awaitable, timeout=None):
        # Cancel the probe coroutine and signal the deadline.
        import inspect
        if inspect.iscoroutine(awaitable):
            awaitable.close()
        raise asyncio.TimeoutError()

    monkeypatch.setattr(asyncio, "wait_for", fake_wait_for)
    r = client.post("/backends/model/test", data={"model_id": "org/model"})
    assert r.status_code == 504
    assert "timed out" in r.json()["error"]


# ---- POST /backends/model/probe_all --------------------------------------------


def test_probe_all_400_without_token(client, no_token):
    r = client.post("/backends/model/probe_all")
    assert r.status_code == 400


def test_probe_all_probes_every_curated_model(client, with_token, monkeypatch):
    msg = SimpleNamespace(
        content=None,
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="get_weather", arguments="{}"))],
    )
    _fake_async_openai(monkeypatch, message=msg)
    persisted = []
    monkeypatch.setattr(llm_models, "write_measured_latency",
                        lambda mid, ms: persisted.append(mid) or "medium")

    r = client.post("/backends/model/probe_all")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    ids = [row["model_id"] for row in body["results"]]
    assert ids == [m.id for m in llm_models.CURATED_MODELS]
    assert all(row["ok"] and row["tier"] == "medium" for row in body["results"])
    assert sorted(persisted) == sorted(ids)


def test_probe_all_isolates_per_model_failures(client, with_token, monkeypatch):
    """One model exploding must not take down the whole probe sweep."""
    msg = SimpleNamespace(
        content=None,
        tool_calls=[SimpleNamespace(function=SimpleNamespace(
            name="get_weather", arguments="{}"))],
    )
    first_id = llm_models.CURATED_MODELS[0].id
    _captured = {}

    class _FlakyClient:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(create=self._create))

        async def _create(self, **kwargs):
            if kwargs["model"] == first_id:
                raise RuntimeError("boom")
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    import openai
    monkeypatch.setattr(openai, "AsyncOpenAI", _FlakyClient)
    monkeypatch.setattr(llm_models, "write_measured_latency",
                        lambda mid, ms: "slow")

    r = client.post("/backends/model/probe_all")
    body = r.json()
    by_id = {row["model_id"]: row for row in body["results"]}
    assert by_id[first_id]["ok"] is False
    assert by_id[first_id]["error"].startswith("RuntimeError:")
    others = [row for mid, row in by_id.items() if mid != first_id]
    assert others and all(row["ok"] for row in others)


# ---- /voice/select + /voice/preview ----------------------------------------------


def test_voice_select_persists_engine(client, monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.tts import engines as tts
    monkeypatch.setattr(tts, "ENGINE_CONFIG_FILE", tmp_path / "engine.txt")
    r = client.post("/voice/select", data={"engine": "espeak"})
    assert r.status_code == 200
    assert r.json() == {"ok": True, "engine": "espeak"}
    assert (tmp_path / "engine.txt").read_text().strip() == "espeak"


def test_voice_select_500s_on_bad_engine(client, monkeypatch):
    from reachy_subconscious_expression_app.tts import engines as tts

    def reject(engine):
        raise ValueError(f"unknown engine {engine!r}")
    monkeypatch.setattr(tts, "set_selection", reject)
    r = client.post("/voice/select", data={"engine": "shouting"})
    assert r.status_code == 500
    assert r.json()["ok"] is False


def test_voice_preview_speaks_and_reports_resolved_engine(client, monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.tts as tts_pkg
    from reachy_subconscious_expression_app.tts import engines as tts
    from reachy_subconscious_expression_app.tts import gate as tts_gate
    from reachy_subconscious_expression_app.expression import animation_audio as aa
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    tts_gate.set_enabled(True)
    spoken = []
    def _fake_speak(text, engine=None, voice=None, instructions=None):
        spoken.append((text, engine))
        return True
    monkeypatch.setattr(tts_pkg, "speak", _fake_speak)
    monkeypatch.setattr(tts, "get_engine",
                        lambda override=None: ("espeak", MagicMock()))
    r = client.post("/voice/preview", data={"text": "test line", "engine": ""})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["engine_id"] == "espeak"
    assert "announce_armed" in body
    assert spoken == [("test line", None)]


def test_voice_preview_refuses_when_speakers_mute_all(client, monkeypatch, tmp_path):
    """Mute-all latch (master off + pre_silent_volume) must not report Speak ok."""
    from reachy_subconscious_expression_app.tts import gate as tts_gate
    from reachy_subconscious_expression_app.expression import animation_audio as aa
    monkeypatch.setattr(tts_gate, "ENABLED_FILE", tmp_path / "tts-enabled")
    monkeypatch.setattr(aa, "POLICY_FILE", tmp_path / "animation-audio.json")
    aa.invalidate_policy_cache()
    tts_gate.set_enabled(True)
    # Latched mute-all: master off + pre_silent_volume set
    aa.set_sound_enabled(True)
    aa.set_sound_enabled(False)  # latches volume if ctl available; ensure latch field
    monkeypatch.setattr(aa, "sound_enabled", lambda: False)
    monkeypatch.setattr(aa, "pre_silent_volume", lambda: 50)
    r = client.post("/voice/preview", data={"text": "silent room", "arm": "1"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert body.get("speakers_muted") is True
    assert "mute" in (body.get("error") or "").lower() or "vol" in (body.get("error") or "").lower()
