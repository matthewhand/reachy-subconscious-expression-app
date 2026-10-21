"""Issue #111 — default wake-word set is okay_nabu only; list is configurable
via user setting and REACHY_WAKE_WORDS (REACHY_WAKE_MODELS stays as alias)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import (
    DEFAULT_WAKE_MODELS,
    ConsciousHook,
    Guardian,
    resolve_wake_models,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.wakewords import armed_set
from tests.unit.wakewords.test_wake_armed_set import FakeListener

_FAKE_MODELS = {
    "okay_nabu": object(),
    "okay_computer": object(),
    "hey_mycroft": object(),
    "hey_home_assistant": object(),
    "choo_choo_homie": object(),
    "alexa": object(),
}


@pytest.fixture(autouse=True)
def _bundled_models(monkeypatch):
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.wakewords.registry.list_models",
        lambda library=None, **k: dict(_FAKE_MODELS),
    )


def test_default_wake_models_are_only_okay_nabu():
    assert DEFAULT_WAKE_MODELS == ["okay_nabu"]
    assert "okay_computer" not in DEFAULT_WAKE_MODELS
    assert "hey_mycroft" not in DEFAULT_WAKE_MODELS
    assert "hey_home_assistant" not in DEFAULT_WAKE_MODELS
    assert "choo_choo_homie" not in DEFAULT_WAKE_MODELS
    assert "alexa" not in DEFAULT_WAKE_MODELS


def test_resolve_defaults_to_okay_nabu_only(monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_WORDS", raising=False)
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    assert resolve_wake_models() == ["okay_nabu"]


def test_reachy_wake_words_env_beats_defaults(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_WORDS", "okay_nabu,alexa")
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    assert resolve_wake_models() == ["okay_nabu", "alexa"]


def test_reachy_wake_words_beats_legacy_wake_models(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_WORDS", "hey_mycroft")
    monkeypatch.setenv("REACHY_WAKE_MODELS", "alexa")
    assert resolve_wake_models() == ["hey_mycroft"]


def test_legacy_wake_models_env_still_works(monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_WORDS", raising=False)
    monkeypatch.setenv("REACHY_WAKE_MODELS", "choo_choo_homie")
    assert resolve_wake_models() == ["choo_choo_homie"]


def test_user_setting_beats_env(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_WORDS", "alexa")
    us.set_value("wake_words", "okay_nabu,hey_mycroft")
    assert resolve_wake_models() == ["okay_nabu", "hey_mycroft"]


def test_file_beats_user_setting(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_WORDS", "alexa")
    us.set_value("wake_words", "okay_nabu")
    armed_set.set_armed(["hey_mycroft"], default="hey_mycroft")
    assert resolve_wake_models() == ["hey_mycroft"]


def test_explicit_env_value_skips_user_setting():
    us.set_value("wake_words", "hey_mycroft")
    assert resolve_wake_models("okay_nabu") == ["okay_nabu"]
    assert resolve_wake_models("") == ["okay_nabu"]


def test_user_setting_wake_words_is_csv_and_voice_reachable():
    assert "wake_words" in us.ALLOWED
    assert us.set_value("wake_words", "okay_nabu, alexa") == "okay_nabu,alexa"
    assert us.get("wake_words") == "okay_nabu,alexa"
    with pytest.raises(us.SettingError):
        us.set_value("wake_words", "")
    with pytest.raises(us.SettingError):
        us.set_value("wake_words", "!!!")


def test_guardian_ctor_defaults_to_okay_nabu_only(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_WORDS", raising=False)
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook())
    assert g.wake_models == ["okay_nabu"]
    assert g.wake_model == "okay_nabu"


def test_voice_set_wake_words_persists_and_resolves():
    from reachy_subconscious_expression_app.conscious import conv_settings_tool as cst
    import asyncio

    async def _run():
        return await cst.SetWakeWordsTool()(None, words="okay_nabu, alexa")

    r = asyncio.new_event_loop().run_until_complete(_run())
    assert r["ok"] is True
    assert us.get("wake_words") == "okay_nabu,alexa"
    assert resolve_wake_models() == ["okay_nabu", "alexa"]
    assert "okay nabu" in r["say"].lower() or "okay_nabu" in r["say"]


def test_poll_rearms_when_user_setting_changes(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_WORDS", raising=False)
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook())
    g._listener_factory = FakeListener
    g._listener = FakeListener(g.wake_models)
    g._wake_armed_sig = armed_set.file_signature()
    us.set_value("wake_words", "hey_mycroft")
    assert g._poll_wake_armed_set() is True
    assert g.wake_models == ["hey_mycroft"]
    assert g._listener.model_names == ["hey_mycroft"]
