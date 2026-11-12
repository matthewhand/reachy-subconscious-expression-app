"""M74 — capability announcement + help-word binding contract tests."""

from __future__ import annotations

from reachy_subconscious_expression_app.core import capabilities


def test_help_wake_model_is_okay_computer_for_now():
    # Bound to okay_computer until a dedicated 'reachy help' ONNX exists.
    assert capabilities.HELP_WAKE_MODEL == "okay_computer"


def test_humanize_wake_id_replaces_underscores():
    assert capabilities.humanize_wake_id("okay_nabu") == "okay nabu"
    assert capabilities.humanize_wake_id("hey_home_assistant") == "hey home assistant"
    assert capabilities.humanize_wake_id("choo_choo_homie") == "choo choo homie"


def test_spoken_role_sanitizes_for_speech():
    assert capabilities._spoken_role("General assistant (default)") == "general assistant"
    assert capabilities._spoken_role("Banter / quick answers") == "banter or quick answers"
    assert capabilities._spoken_role("Home Assistant / smart-home") == "home assistant or smart home"


def test_announcement_enumerates_armed_personas():
    armed = ["okay_nabu", "hey_luna"]
    text = capabilities.build_capability_announcement(armed)
    assert text.startswith("Reachy online.")
    assert "okay nabu" in text
    assert "Nabu" in text
    assert "hey luna" in text
    assert "Luna" in text
    # always tells the user how to end a conversation
    assert "stop to end a conversation" in text


def test_announcement_skips_help_model_as_a_persona_but_advertises_help():
    armed = ["okay_nabu", "okay_computer"]
    text = capabilities.build_capability_announcement(armed)
    # okay_computer must NOT be announced as waking the Computer persona
    assert "wake Computer" not in text
    # but it IS advertised as the help word
    assert "okay computer" in text
    assert "hear this list again" in text


def test_announcement_ends_on_help_word_so_a_late_listener_can_replay():
    # The help-replay line must be the LAST thing spoken: if the user tuned
    # in late and missed the persona wake-words, they still hear how to repeat
    # the whole list.
    armed = ["okay_nabu", "hey_luna", "okay_computer"]
    text = capabilities.build_capability_announcement(armed)
    assert text.rstrip().endswith("hear this list again.")
    # ...and it comes AFTER the stop-word line.
    assert text.index("stop to end a conversation") < text.index("hear this list again")


def test_announcement_omits_help_line_when_help_word_not_armed():
    armed = ["okay_nabu"]
    text = capabilities.build_capability_announcement(armed)
    assert "okay computer" not in text
    assert "hear this list again" not in text
    assert "stop to end a conversation" in text


def test_announcement_includes_spoken_role():
    text = capabilities.build_capability_announcement(["hey_home_assistant"])
    assert "Casey" in text
    assert "home assistant or smart home" in text.lower()


def test_announcement_skips_unknown_wake_ids():
    text = capabilities.build_capability_announcement(["okay_nabu", "totally_unknown_xyz"])
    assert "totally" not in text
    assert "Nabu" in text


def test_announcement_custom_help_model():
    text = capabilities.build_capability_announcement(
        ["okay_nabu", "hey_luna"], help_model="hey_luna",
    )
    # hey_luna becomes the help action, so it's not enumerated as a persona...
    assert "wake Luna" not in text
    # ...but is advertised as the help word
    assert "hey luna" in text
    assert "hear this list again" in text


def test_alexa_routes_to_lex_chat_when_guard_wake_disabled(monkeypatch):
    import importlib
    from reachy_subconscious_expression_app.core import capabilities

    monkeypatch.setenv("REACHY_GUARD_WAKE_MODEL", "none")
    importlib.reload(capabilities)
    try:
        assert capabilities.GUARD_WAKE_MODEL == ""
        assert capabilities.wake_mode_for("alexa") == "chat — Lex"
    finally:
        monkeypatch.delenv("REACHY_GUARD_WAKE_MODEL", raising=False)
        importlib.reload(capabilities)
