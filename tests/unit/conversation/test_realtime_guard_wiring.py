"""Issue #71: wiring of the realtime cost guard into conv_manager, the
guardian wake dispatch, the WebUI arm button and the voice arm tool.

No network anywhere: the stock handler module is a fake written to tmp.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import os
import sys
import textwrap

import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg


@pytest.fixture
def guard_env(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    pf = tmp_path / "pipes.json"
    pf.write_text(json.dumps({"hey_mycroft": {"conversation": "openai",
                                              "realtime_model": "gpt-realtime-2"}}))
    monkeypatch.setenv("REACHY_WAKE_PIPELINE_FILE", str(pf))
    for k in ("OPENAI_BASE_URL", "OPENAI_API_BASE", "MODEL_NAME", "BACKEND_PROVIDER",
              "REACHY_RT_ENABLED"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-lan")
    monkeypatch.setenv("OPENAI_BASE_URL", "http://litellm.invalid/v1")
    monkeypatch.setenv("CONVERSATION_BACKEND", "local")
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-test-realtime")
    rg._reset_for_tests()
    yield tmp_path
    rg._reset_for_tests()


@pytest.fixture
def live_wake(monkeypatch):
    def set_(wake_id):
        class _P:
            id = wake_id
        monkeypatch.setattr(
            "reachy_subconscious_expression_app.identity.personas.current_persona",
            lambda: _P())
    return set_


@pytest.fixture
def fake_stock(tmp_path, monkeypatch):
    """A fake ``reachy_mini_conversation_app.openai_realtime`` on disk so
    ``importlib.reload`` can recover the genuine class after another
    session rebound the module attribute."""
    root = tmp_path / "fakestock"
    pkg = root / "reachy_mini_conversation_app"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("")
    (pkg / "openai_realtime.py").write_text(textwrap.dedent("""
        class OpenaiRealtimeHandler:
            def __init__(self, *a, **k):
                self.connection = None
    """))
    for name in list(sys.modules):
        if name.startswith("reachy_mini_conversation_app"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.syspath_prepend(str(root))
    mod = importlib.import_module("reachy_mini_conversation_app.openai_realtime")
    return mod


def _ok_ticket():
    rg.arm(source="test")
    return rg.authorize(cfg=rg.GuardConfig.from_env(), locked=False, estopped=False)


# ------------------------------------------------------------- conv_manager
def test_openai_wake_without_authorisation_stays_local(guard_env, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    live_wake("hey_mycroft")
    assert cm._apply_wake_openai_realtime() is False  # not armed -> no ticket
    assert os.environ["CONVERSATION_BACKEND"] == "local"
    assert os.environ["OPENAI_API_KEY"] == "sk-litellm-lan"


def test_authorize_wake_realtime_needs_enabled_and_armed(guard_env, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    live_wake("hey_mycroft")
    rg.arm(source="test")
    assert cm._authorize_wake_realtime() is None  # disabled by default
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    t = cm._authorize_wake_realtime()
    assert t is not None and t.model == "gpt-realtime-mini"


def test_authorize_wake_realtime_ignores_local_wake(guard_env, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    rg.arm(source="test")
    live_wake("okay_nabu")
    assert cm._authorize_wake_realtime() is None
    assert rg.arm_status() is not None  # arm kept for the real target


def test_authorize_wake_realtime_refuses_when_locked(guard_env, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.behaviours import sleep_lock
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setattr(sleep_lock, "is_locked", lambda: True)
    rg.arm(source="test")
    live_wake("hey_mycroft")
    assert cm._authorize_wake_realtime() is None


def test_ticketed_session_keeps_lan_key_and_base_url_untouched(guard_env, live_wake,
                                                               monkeypatch, fake_stock):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    live_wake("hey_mycroft")
    assert _ok_ticket().ok
    with cm.managed_hf_conv_session():
        assert os.environ["CONVERSATION_BACKEND"] == "openai"
        assert os.environ["BACKEND_PROVIDER"] == "openai"
        # the real key must NOT be put in the process-wide env: other
        # threads' OpenAI SDK clients would send it (and bill it).
        assert os.environ["OPENAI_API_KEY"] == "sk-litellm-lan"
        assert os.environ["OPENAI_BASE_URL"] == "http://litellm.invalid/v1"
        assert "sk-test-realtime" not in os.environ.get("OPENAI_API_KEY", "")
        bound = fake_stock.OpenaiRealtimeHandler
        assert getattr(bound, "_guard_is_guarded", False) is True
    assert os.environ["CONVERSATION_BACKEND"] == "local"


def test_guarded_bind_uses_genuine_stock_class_after_rebind(guard_env, live_wake,
                                                           monkeypatch, fake_stock):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    class LocalPipelineHandler:  # stand-in: an earlier local session's rebind
        pass
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    live_wake("hey_mycroft")
    fake_stock.OpenaiRealtimeHandler = LocalPipelineHandler  # earlier local session
    assert _ok_ticket().ok
    cls = cm._bind_guarded_openai_handler()
    mod = sys.modules["reachy_mini_conversation_app.openai_realtime"]
    assert mod.OpenaiRealtimeHandler is cls
    assert not issubclass(cls, LocalPipelineHandler)
    assert cls.__mro__[1].__name__ == "OpenaiRealtimeHandler"


def test_release_without_connection_refunds_reservation(guard_env, monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    d = _ok_ticket()
    rg.release(d.ticket)  # conv crashed before the handler ever connected
    assert rg.Ledger().today()["seconds"] == 0


def test_release_after_connect_keeps_full_reservation(guard_env, monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    d = _ok_ticket()
    d.ticket.connected = True
    rg.release(d.ticket)  # handler never reported usage: assume the worst
    assert rg.Ledger().today()["seconds"] == 60


def test_end_callback_signals_sleep_and_stop(monkeypatch):
    import threading
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.core import live_contracts
    written = []
    monkeypatch.setattr(live_contracts, "write_guardian_request",
                        lambda verb, arg=None: written.append((verb, arg)) or True)
    ev = threading.Event()
    cb = cm._realtime_end_callback(ev)
    cb("max_session")
    assert ev.is_set()
    assert written == [(live_contracts.VERB_SLEEP, "plain")]


def test_abort_check_reports_lock_estop_and_stop(monkeypatch):
    import threading
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.behaviours import estop_latch, sleep_lock
    ev = threading.Event()
    state = {"lock": False, "estop": False}
    monkeypatch.setattr(sleep_lock, "is_locked", lambda: state["lock"])
    monkeypatch.setattr(estop_latch, "is_latched", lambda: state["estop"])
    chk = cm._realtime_abort_check(ev)
    assert chk() is None
    state["estop"] = True
    assert chk() == "estop"
    state["estop"] = False
    state["lock"] = True
    assert chk() == "sleep_locked"
    state["lock"] = False
    ev.set()
    assert chk() == "stopped"


# ------------------------------------------------------------- guardian wake
@pytest.fixture
def sleeping_guardian(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.conscious.hook import ConsciousHook
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.subconscious.state_machine import State, StateMachine
    from reachy_subconscious_expression_app.wakewords import mode_map

    class RecordingHook(ConsciousHook):
        def __init__(self):
            self.events = []
        def start(self): self.events.append("start")
        def stop(self): self.events.append("stop")

    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    mode_map.set_mode("hey_mycroft", "idle")
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    return g


def test_idle_mapped_mycroft_stays_idle_when_not_armed(guard_env, sleeping_guardian, monkeypatch):
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    g = sleeping_guardian
    g._on_wake_event("hey_mycroft", 0.95)
    assert g.state.current != State.LISTENING


def test_armed_mycroft_routes_to_chat_once(guard_env, sleeping_guardian, monkeypatch, caplog):
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    rg.arm(source="test")
    g = sleeping_guardian
    with caplog.at_level(logging.INFO):
        g._on_wake_event("hey_mycroft", 0.95)
    assert g.state.current == State.LISTENING
    assert "realtime" in caplog.text.lower()


def test_armed_but_disabled_mycroft_stays_idle(guard_env, sleeping_guardian):
    from reachy_subconscious_expression_app.subconscious.state_machine import State
    rg.arm(source="test")
    g = sleeping_guardian
    g._on_wake_event("hey_mycroft", 0.95)
    assert g.state.current != State.LISTENING


# ------------------------------------------------------------- webui
@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    import reachy_subconscious_expression_app.webui.server as server
    return TestClient(server.app)


def test_status_endpoint_reports_without_secrets(guard_env, client):
    r = client.get("/realtime/status")
    assert r.status_code == 200
    body = r.json()
    assert body["enabled"] is False and body["armed"] is False
    assert body["model"] == "gpt-realtime-mini"
    assert body["key_present"] is True
    assert "sk-test-realtime" not in r.text and "sk-litellm" not in r.text


def test_arm_endpoint_refuses_when_disabled(guard_env, client):
    r = client.post("/realtime/arm")
    assert r.status_code == 409
    assert r.json()["ok"] is False and r.json()["reason"] == "disabled"
    assert rg.arm_status() is None


def test_arm_endpoint_arms_when_enabled(guard_env, client, monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    r = client.post("/realtime/arm")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True and r.json()["armed"] is True
    assert rg.arm_status()["source"] == "webui"


def test_arm_endpoint_refuses_when_budget_spent(guard_env, client, monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    rg.Ledger().charge(seconds=120, usd=0.0)
    r = client.post("/realtime/arm")
    assert r.status_code == 409 and r.json()["reason"] == "daily_seconds_spent"


def test_disarm_endpoint(guard_env, client, monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    client.post("/realtime/arm")
    r = client.post("/realtime/disarm")
    assert r.status_code == 200 and rg.arm_status() is None


def test_workspace_controls_has_arm_button(client):
    assert client.get("/workspace").status_code == 200
    js = client.get("/static/workspace.js")
    assert js.status_code == 200
    assert 'data-testid="realtime-arm"' in js.text
    assert "/realtime/arm" in js.text and "/realtime/status" in js.text


# ------------------------------------------------------------- voice arm tool
def test_voice_tool_start_phrases_are_listed():
    """User-facing phrases the local chat matches to start the test."""
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    desc = t.ArmRealtimeTestTool().description.lower()
    assert t.START_PHRASES
    for phrase in t.START_PHRASES:
        assert phrase.lower() in desc, phrase
    assert "hey mycroft" not in desc
    assert "go to sleep" not in desc


def test_voice_arm_tool_hands_off_without_sleep(guard_env, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    from reachy_subconscious_expression_app.core import live_contracts
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    slept, handed = [], []
    tool = t.ArmRealtimeTestTool(
        sleep_signal=lambda reason: slept.append(reason) or True,
        handoff_signal=lambda: handed.append("handoff") or True,
    )
    out = asyncio.run(tool())
    assert out["status"] == "starting"
    assert "60" in out["detail"]
    assert "hey mycroft" not in out["detail"].lower()
    assert "sleep" not in out["detail"].lower()
    assert rg.arm_status()["source"] == "voice"
    assert rg.handoff_pending() is True
    assert handed == ["handoff"]
    assert slept == []
    assert t.TOOL_NAME == "arm_openai_voice_test"
    assert live_contracts.VERB_HANDOFF_REALTIME == "handoff_realtime"


def test_voice_arm_tool_default_writes_handoff_verb(guard_env, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    from reachy_subconscious_expression_app.core import live_contracts
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    out = asyncio.run(t.ArmRealtimeTestTool()())
    assert out["status"] == "starting"
    queued = live_contracts.drain_guardian_requests()
    assert any(verb == live_contracts.VERB_HANDOFF_REALTIME for verb, _arg in queued)
    assert not any(verb == live_contracts.VERB_SLEEP for verb, _arg in queued)


def test_voice_arm_tool_refuses_when_disabled(guard_env):
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    tool = t.ArmRealtimeTestTool(handoff_signal=lambda: True)
    out = asyncio.run(tool())
    assert out["status"] == "refused" and out["reason"] == "disabled"
    assert rg.arm_status() is None
    assert rg.handoff_pending() is False


def test_voice_arm_tool_refuses_when_locked(guard_env, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    from reachy_subconscious_expression_app.behaviours import sleep_lock
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setattr(sleep_lock, "is_locked", lambda: True)
    out = asyncio.run(t.ArmRealtimeTestTool(handoff_signal=lambda: True)())
    assert out["status"] == "refused" and out["reason"] == "sleep_locked"
    assert rg.arm_status() is None
    assert rg.handoff_pending() is False


def test_voice_arm_tool_not_installed_when_disabled(guard_env, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_realtime_tool as t
    assert t.install_realtime_arm_tool() is None


def test_authorize_wake_realtime_honors_handoff_from_local_persona(
        guard_env, live_wake, monkeypatch):
    """okay_nabu (local pipeline) can still open the guarded session after a
    chat handoff — no hey_mycroft wake required."""
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    live_wake("okay_nabu")
    rg.arm(source="voice")
    rg.request_handoff()
    ticket = cm._authorize_wake_realtime()
    assert ticket is not None and ticket.model == "gpt-realtime-mini"
    assert rg.handoff_pending() is False
    assert rg.arm_status() is None  # consumed by authorize


def test_authorize_wake_realtime_local_without_handoff_keeps_arm(
        guard_env, live_wake, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    live_wake("okay_nabu")
    rg.arm(source="voice")
    assert cm._authorize_wake_realtime() is None
    assert rg.arm_status() is not None


def test_handoff_verb_restarts_conversation_without_sleep(
        guard_env, sleeping_guardian, monkeypatch):
    from reachy_subconscious_expression_app.core import live_contracts
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    g = sleeping_guardian
    g.state = StateMachine(initial=State.LISTENING)
    slept = []
    monkeypatch.setattr(g, "sleep", lambda *a, **k: slept.append(k) or True)
    monkeypatch.setattr(g, "_leave_statue", lambda *a, **k: None)
    monkeypatch.setattr(g, "_chat_volume_up", lambda *a, **k: None)
    monkeypatch.setattr(g, "_chat_volume_restore", lambda *a, **k: None)
    g._handle_request_verb(live_contracts.VERB_HANDOFF_REALTIME, "voice")
    assert g.conscious.events == ["stop", "start"]
    assert slept == []


@pytest.mark.parametrize("wake_id,handoff", [("hey_mycroft", False), ("okay_nabu", True)])
def test_pipecat_auto_does_not_consume_realtime_arm(guard_env, live_wake, monkeypatch, wake_id, handoff):
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.conversation import voice_mode

    live_wake(wake_id)
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setenv("REACHY_WAKEWORD_VOICE_MODES", f"{wake_id}:haru")
    rg.arm(source="test")
    if handoff:
        rg.request_handoff()

    voice_mode.set_mode("auto")
    voice_mode.clear_session_override()
    assert cm._authorize_wake_realtime() is None
    assert rg.arm_status() is not None
    assert rg.active_ticket() is None
    assert rg.handoff_pending() is handoff

    voice_mode.set_mode("local")
    voice_mode.clear_session_override()
    assert cm._authorize_wake_realtime() is not None
    assert rg.handoff_pending() is False
    assert rg.arm_status() is None


@pytest.mark.parametrize("provider", ["huggingface", "openai", "gemini"])
def test_pipecat_auto_reaches_local_handler_despite_stale_provider(
        guard_env, live_wake, fake_stock, monkeypatch, provider):
    from unittest.mock import MagicMock
    from types import ModuleType, SimpleNamespace
    from reachy_subconscious_expression_app.conscious import conv_manager as cm
    from reachy_subconscious_expression_app.conversation import backend_selector, voice_mode
    from reachy_subconscious_expression_app.core import provider_mode, user_settings

    class LocalPipelineHandler:
        def __init__(self, *args, **kwargs):
            pass

    local_module = ModuleType("reachy_subconscious_expression_app.conversation.local_pipeline")
    local_module.LocalPipelineHandler = LocalPipelineHandler
    monkeypatch.setitem(sys.modules, local_module.__name__, local_module)
    vendor_config = ModuleType("reachy_mini_conversation_app.config")
    vendor_config.BACKEND_PROVIDER = provider
    vendor_config.config = SimpleNamespace(BACKEND_PROVIDER=provider)
    monkeypatch.setitem(sys.modules, vendor_config.__name__, vendor_config)
    stock_handler = fake_stock.OpenaiRealtimeHandler

    live_wake("hey_mycroft")
    monkeypatch.setenv("CONVERSATION_BACKEND", provider)
    monkeypatch.setenv("BACKEND_PROVIDER", provider)
    monkeypatch.setenv("REACHY_WAKEWORD_VOICE_MODES", "hey_mycroft:haru")
    persisted_backend = None if provider == "huggingface" else provider
    monkeypatch.setattr(provider_mode, "desired_llm_backend", lambda: persisted_backend)
    user_settings.set_value("processing_scope", "cloud")
    user_settings.set_value("voice_mode", "auto")
    voice_mode.clear_session_override()
    captured = []

    def run_vendor(*args, **kwargs):
        captured.append((
            os.environ["CONVERSATION_BACKEND"],
            os.environ["BACKEND_PROVIDER"],
            fake_stock.OpenaiRealtimeHandler,
            vendor_config.BACKEND_PROVIDER,
            vendor_config.config.BACKEND_PROVIDER,
        ))

    assert backend_selector.get_handler_module_class() == (
        "reachy_subconscious_expression_app.conversation.local_pipeline",
        "LocalPipelineHandler",
    )
    assert isinstance(backend_selector.get_realtime_handler(None), LocalPipelineHandler)
    manager = cm.ConvManager(reachy=MagicMock())
    manager._load_conv = lambda: (
        run_vendor, SimpleNamespace(MovementManager=MagicMock()),
        SimpleNamespace(HeadWobbler=MagicMock()),
    )
    manager._load_handler_modules = lambda: []
    manager.run()

    assert captured == [("local", "openai", LocalPipelineHandler, "openai", "openai")]
    assert os.environ["CONVERSATION_BACKEND"] == provider
    assert os.environ["BACKEND_PROVIDER"] == provider
    assert vendor_config.BACKEND_PROVIDER == provider
    assert vendor_config.config.BACKEND_PROVIDER == provider
    assert fake_stock.OpenaiRealtimeHandler is stock_handler
