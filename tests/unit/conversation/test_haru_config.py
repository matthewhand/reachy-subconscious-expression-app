"""Haru character card + steering options for Reachy (issue #273)."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.conversation import haru_config as hcfg


@pytest.fixture(autouse=True)
def _iso(tmp_path, monkeypatch):
    monkeypatch.setenv(hcfg.FILE_ENV, str(tmp_path / "haru.json"))
    hcfg.reset_cache_for_tests()
    yield
    hcfg.reset_cache_for_tests()


def test_defaults_are_english_reachy_card_with_official_sampling():
    cfg = hcfg.load()
    assert cfg["language"] == "en"
    assert cfg["name"] == ""  # empty -> the active Reachy persona's name
    assert cfg["backchannel"] == "low"
    assert cfg["guidance_scale"] == 1.5
    assert cfg["eop_bias"] == 0.0
    assert cfg["temperature"] == 0.7
    assert cfg["speak_first"] is False


def test_start_message_has_sample_rate_and_only_set_fields():
    msg = hcfg.start_message(hcfg.load())
    assert msg["type"] == "start"
    assert msg["sample_rate"] == 24000
    assert msg["language"] == "en" and msg["name"]
    assert "persona" in msg and msg["persona"]
    assert "tools" not in msg and "system_prompt" not in msg
    assert all(v not in ("", None) for v in msg.values())


def test_empty_persona_falls_back_to_reachy_persona(monkeypatch):
    monkeypatch.setattr(hcfg, "_reachy_persona_text", lambda: "A tiny cheerful robot.")
    hcfg.save({"persona": ""})
    msg = hcfg.start_message(hcfg.load())
    assert msg["persona"] == "A tiny cheerful robot."


def test_empty_name_follows_the_active_persona(monkeypatch):
    monkeypatch.setattr(hcfg, "_reachy_persona_name", lambda: "Nabu")
    assert hcfg.start_message(hcfg.load())["name"] == "Nabu"
    monkeypatch.setattr(hcfg, "_reachy_persona_name", lambda: "")
    assert hcfg.start_message(hcfg.load())["name"] == "Reachy"
    hcfg.save({"name": "Ritchie"})
    assert hcfg.start_message(hcfg.load())["name"] == "Ritchie"


def test_persona_is_capped_and_control_chars_stripped():
    out = hcfg.save({"persona": "hi\x00 there " + "x" * 5000})
    assert "\x00" not in out["persona"]
    assert len(out["persona"]) <= hcfg.MAX_TEXT


def test_card_requires_a_language_not_auto():
    with pytest.raises(ValueError):
        hcfg.save({"language": "auto", "name": "Reachy"})


@pytest.mark.parametrize("key,value", [
    ("guidance_scale", 2.5), ("guidance_scale", 0.5),
    ("eop_bias", 50), ("temperature", -1),
    ("backchannel", "loud"), ("language", "xx"),
])
def test_out_of_range_values_are_rejected(key, value):
    with pytest.raises(ValueError):
        hcfg.save({key: value})


def test_save_persists_and_round_trips():
    hcfg.save({"backchannel": "mid", "eop_bias": -1.0, "situation": "At home."})
    hcfg.reset_cache_for_tests()
    cfg = hcfg.load()
    assert cfg["backchannel"] == "mid" and cfg["eop_bias"] == -1.0
    assert hcfg.start_message(cfg)["situation"] == "At home."


def test_unsupported_capabilities_are_declared():
    caps = hcfg.CAPABILITIES
    assert caps["tools"]["supported"] is False and caps["tools"]["reason"]
    assert caps["persona"]["supported"] is True
