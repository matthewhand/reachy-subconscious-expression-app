"""Issue #119 — selectable remote STT (MOSS primary, Whisper fallback)."""

from __future__ import annotations

import logging

import pytest

from reachy_subconscious_expression_app.conversation import remote_stt


def test_remote_model_defaults_to_whisper_1(monkeypatch):
    monkeypatch.delenv(remote_stt.MODEL_ENV, raising=False)
    assert remote_stt.remote_model() == "whisper-1"


def test_remote_model_from_env(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    assert remote_stt.remote_model() == "moss_transcribe_diarize"


def test_fallback_models_keep_whisper_loop(monkeypatch):
    monkeypatch.delenv(remote_stt.FALLBACK_MODEL_ENV, raising=False)
    assert remote_stt.fallback_models() == ("whisper", "whisper-1")
    monkeypatch.setenv(remote_stt.FALLBACK_MODEL_ENV, "whisper-1")
    assert remote_stt.fallback_models() == ("whisper-1",)


def test_strip_moss_inline_tags():
    raw = "[0.07][S01] Hello.[1.44]"
    assert remote_stt.strip_moss_tags(raw) == "Hello."
    assert remote_stt.strip_moss_tags(
        "[1.00][S02] Hey Riki [2.50] how are you?"
    ) == "Hey Riki how are you?"
    assert remote_stt.strip_moss_tags("plain text") == "plain text"
    assert remote_stt.strip_moss_tags("") == ""


def test_primary_and_fallback_timeouts_are_separate(monkeypatch):
    monkeypatch.delenv(remote_stt.PRIMARY_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv(remote_stt.FALLBACK_TIMEOUT_ENV, raising=False)
    monkeypatch.delenv("LOCAL_STT_REMOTE_TIMEOUT_S", raising=False)
    assert remote_stt.primary_timeout_s() == pytest.approx(9.0)
    assert remote_stt.fallback_timeout_s() == pytest.approx(5.0)
    monkeypatch.setenv(remote_stt.PRIMARY_TIMEOUT_ENV, "1.5")
    monkeypatch.setenv(remote_stt.FALLBACK_TIMEOUT_ENV, "6.0")
    assert remote_stt.primary_timeout_s() == pytest.approx(1.5)
    assert remote_stt.fallback_timeout_s() == pytest.approx(6.0)


def test_primary_timeout_falls_back_to_legacy_remote_budget(monkeypatch):
    monkeypatch.delenv(remote_stt.PRIMARY_TIMEOUT_ENV, raising=False)
    monkeypatch.setenv("LOCAL_STT_REMOTE_TIMEOUT_S", "1.25")
    assert remote_stt.primary_timeout_s() == pytest.approx(1.25)
    assert remote_stt.fallback_timeout_s() == pytest.approx(5.0)


def test_lan_headers_use_only_local_stt_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-must-not-leave")
    monkeypatch.setenv(remote_stt.KEY_ENV, "lan-stt-token")
    headers = remote_stt.lan_stt_headers()
    assert headers.get("Authorization") == "Bearer lan-stt-token"
    dumped = str(headers)
    assert "sk-litellm" not in dumped
    assert "OPENAI" not in dumped


def test_lan_headers_omit_auth_when_local_key_missing(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm-must-not-leave")
    monkeypatch.delenv(remote_stt.KEY_ENV, raising=False)
    assert remote_stt.lan_stt_headers() == {}


def test_fix_name_mishearings_word_boundary_only(monkeypatch):
    monkeypatch.delenv(remote_stt.NAME_ALIASES_ENV, raising=False)
    assert remote_stt.fix_name_mishearings("Hey Riki") == "Hey Reachy"
    assert remote_stt.fix_name_mishearings("ricky, listen") == "Reachy, listen"
    assert remote_stt.fix_name_mishearings("Reiki and Rikki") == "Reachy and Reachy"
    assert remote_stt.fix_name_mishearings("rickshaw nearby") == "rickshaw nearby"
    assert remote_stt.fix_name_mishearings("Reachy already") == "Reachy already"


def test_name_aliases_are_configurable(monkeypatch):
    monkeypatch.setenv(remote_stt.NAME_ALIASES_ENV, "richie,reechy")
    assert remote_stt.fix_name_mishearings("Hi Richie") == "Hi Reachy"
    assert remote_stt.fix_name_mishearings("Hey Riki") == "Hey Riki"


def test_polish_keeps_speaker_tags_then_fixes_name():
    assert remote_stt.polish_transcript(
        "[0.07][S01] Hey Riki.[1.44]"
    ) == "[S01] Hey Reachy."


def test_mishearing_regex_is_cached(monkeypatch):
    monkeypatch.delenv(remote_stt.NAME_ALIASES_ENV, raising=False)
    remote_stt._mishearing_pattern.cache_clear()
    assert remote_stt.fix_name_mishearings("Hey Riki") == "Hey Reachy"
    assert remote_stt.fix_name_mishearings("Hey Rikki") == "Hey Reachy"
    info = remote_stt._mishearing_pattern.cache_info()
    assert info.hits >= 1
    assert info.currsize >= 1


def test_backend_labels_derived_and_overridable(monkeypatch):
    monkeypatch.delenv(remote_stt.PRIMARY_LABEL_ENV, raising=False)
    monkeypatch.delenv(remote_stt.FALLBACK_LABEL_ENV, raising=False)
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    assert "MOSS" in remote_stt.primary_label()
    assert remote_stt.fallback_label() == "Whisper"
    monkeypatch.setenv(remote_stt.PRIMARY_LABEL_ENV, "MOSS diarize")
    monkeypatch.setenv(remote_stt.FALLBACK_LABEL_ENV, "Whisper box")
    assert remote_stt.primary_label() == "MOSS diarize"
    assert remote_stt.fallback_label() == "Whisper box"
    assert remote_stt.backend_label("primary") == "MOSS diarize"
    assert remote_stt.backend_label("fallback") == "Whisper box"
    assert remote_stt.backend_label("onboard") == "onboard tiny.en"


def test_labels_contain_no_lan_ips(monkeypatch):
    monkeypatch.setenv(remote_stt.MODEL_ENV, "moss-diarize")
    blob = " ".join([
        remote_stt.primary_label(),
        remote_stt.fallback_label(),
        remote_stt.stack_notes(),
    ])
    assert "10.0." not in blob
    assert "192.168." not in blob
    assert "Whisper STT (" not in blob
