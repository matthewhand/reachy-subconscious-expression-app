"""Speech-text sanitizer: strip markdown before TTS; keep emoji as a side channel.

Spoken text must contain no markdown markers and no emoji. Removed emoji are
returned in order so expression can consume them later — this suite never
imports motion / mood writers.
"""

from __future__ import annotations

import inspect

import pytest

from reachy_subconscious_expression_app.tts import speech_text as st


@pytest.fixture(autouse=True)
def _reset_side_channel():
    st.reset_stripped_emoji()
    yield
    st.reset_stripped_emoji()


def _spoken(text: str) -> str:
    return st.sanitize_speech_text(text).text


def test_plain_sentence_unchanged():
    assert _spoken("Hello there, I'm Reachy.") == "Hello there, I'm Reachy."


def test_bold_and_italic_keep_words():
    assert _spoken("This is **bold** and *italic* text.") == (
        "This is bold and italic text."
    )
    assert _spoken("Also __bold__ and _italic_ here.") == (
        "Also bold and italic here."
    )


def test_inline_code_drops_backticks_keeps_words():
    assert _spoken("Call `speak` then rest.") == "Call speak then rest."


def test_fenced_code_block_is_dropped():
    raw = (
        "Here is a snippet.\n"
        "```python\n"
        "print('hi')\n"
        "```\n"
        "Done."
    )
    out = _spoken(raw)
    assert "print" not in out
    assert "```" not in out
    assert "Here is a snippet." in out
    assert "Done." in out


def test_heading_hashes_stripped():
    assert _spoken("# Hello") == "Hello"
    assert _spoken("## Next topic") == "Next topic"


def test_bullet_and_numbered_list_markers_become_pauses():
    raw = "- apples\n- oranges\n1. first\n2. second"
    out = _spoken(raw)
    assert "*" not in out
    assert "-" not in out.split()
    assert "apples" in out and "oranges" in out
    assert "first" in out and "second" in out
    assert not out.startswith("1.")
    assert "," in out or "." in out


def test_blockquote_marker_stripped():
    assert _spoken("> quoted thought") == "quoted thought"


def test_markdown_link_keeps_label():
    assert _spoken("See [the docs](https://example.com/path) now.") == (
        "See the docs now."
    )


def test_bare_url_becomes_link():
    out = _spoken("Open https://example.com/page for more.")
    assert "http" not in out.lower()
    assert "example.com" not in out
    assert "link" in out
    assert "Open" in out


def test_table_pipes_stripped():
    raw = "| a | b |\n| --- | --- |\n| 1 | 2 |"
    out = _spoken(raw)
    assert "|" not in out
    assert "---" not in out
    assert "a" in out and "b" in out


def test_horizontal_rule_dropped():
    out = _spoken("Before\n---\nAfter")
    assert "---" not in out
    assert "Before" in out and "After" in out


def test_html_tags_stripped():
    assert _spoken("Hello <b>there</b> friend.") == "Hello there friend."


def test_emoji_shortcodes_stripped():
    out = _spoken("Hi :smile: friend")
    assert ":smile:" not in out
    assert "Hi" in out and "friend" in out


def test_leftover_lone_markers_stripped():
    out = _spoken("Hello * world _ tilde ~ tick ` hash # end")
    for ch in "*_`#":
        assert ch not in out
    assert "Hello" in out and "world" in out and "end" in out


def test_multiply_digit_asterisk_becomes_times():
    out = _spoken("That is 3*4 apples.")
    assert "*" not in out
    assert "3" in out and "4" in out
    assert "times" in out


def test_punctuation_apostrophes_contractions_kept():
    raw = "Don't worry: it's fine, isn't it?"
    assert _spoken(raw) == raw


def test_non_english_kept():
    raw = "Bonjour, ça va? 你好。"
    assert _spoken(raw) == raw


def test_whitespace_collapsed():
    assert _spoken("Hello    there\n\nfriend") == "Hello there friend" or (
        "Hello there" in _spoken("Hello    there\n\nfriend")
    )
    out = _spoken("Hello    there   friend")
    assert out == "Hello there friend"


def test_unicode_space_and_hyphen_cleanup():
    raw = "Going\u00a0to\u2013sleep\u200b now."
    out = _spoken(raw)
    assert out == "Going to-sleep now."
    assert "\u00a0" not in out
    assert "\u200b" not in out


def test_idempotent():
    raw = "**Hi** `there` 🎉 and [x](https://example.com)"
    once = st.sanitize_speech_text(raw)
    twice = st.sanitize_speech_text(once.text)
    assert twice.text == once.text
    assert twice.emoji == ()


# ---- emoji side channel -------------------------------------------------

def test_emoji_removed_from_speech_and_listed_in_order():
    result = st.sanitize_speech_text("Hi 👍 there 🎉 friend")
    assert result.text == "Hi there friend"
    assert "👍" not in result.text
    assert "🎉" not in result.text
    assert result.emoji == ("👍", "🎉")
    assert st.last_stripped_emoji() == ("👍", "🎉")


def test_take_stripped_emoji_is_oneshot():
    st.sanitize_speech_text("Smile 😊 please")
    assert st.take_stripped_emoji() == ("😊",)
    assert st.take_stripped_emoji() == ()
    assert st.last_stripped_emoji() == ()


def test_spoken_text_contains_no_emoji():
    result = st.sanitize_speech_text("Wave 👋 and heart ❤️")
    assert result.emoji == ("👋", "❤️") or result.emoji[0] == "👋"
    assert not any(ch in result.text for ch in "👋❤️")
    assert "Wave" in result.text and "heart" in result.text


def test_side_channel_not_wired_to_expression_or_motion():
    src = inspect.getsource(st)
    assert "import" not in src or "mood_state" not in src
    assert "motion_executor" not in src
    assert "record_event" not in src
    assert "from ..expression" not in src
    assert "from ...expression" not in src


# ---- chunk boundaries ---------------------------------------------------

def test_bold_split_across_chunks_does_not_speak_markers():
    san = st.SpeechTextSanitizer()
    a = san.feed("Hello **wor")
    b = san.feed("ld** there.")
    tail = san.flush()
    spoken = " ".join(p.text for p in (a, b, tail) if p.text)
    spoken = st.prepare_speech_text(spoken)
    assert "*" not in spoken
    assert "Hello" in spoken and "world" in spoken and "there" in spoken


def test_link_split_across_chunks_keeps_label():
    san = st.SpeechTextSanitizer()
    a = san.feed("See [the")
    b = san.feed(" docs](https://example.com/x) now.")
    tail = san.flush()
    spoken = st.prepare_speech_text(
        " ".join(p.text for p in (a, b, tail) if p.text)
    )
    assert "[" not in spoken and "]" not in spoken
    assert "http" not in spoken.lower()
    assert "docs" in spoken
    assert "See" in spoken


def test_lone_asterisk_held_across_chunks():
    san = st.SpeechTextSanitizer()
    a = san.feed("Hello *")
    assert "*" not in a.text
    b = san.feed("*world**")
    spoken = st.prepare_speech_text((a.text + " " + b.text).strip())
    assert "*" not in spoken
    assert "Hello" in spoken and "world" in spoken


def test_star_then_star_bold_across_stream_chunks():
    """LLM often emits '*' then '*bold**' — both layers must not say 'asterisk'."""
    san = st.SpeechTextSanitizer()
    a = san.feed("*")
    b = san.feed("*bold**")
    tail = san.flush()
    spoken = st.prepare_speech_text(
        " ".join(p.text for p in (a, b, tail) if p.text)
    )
    assert "*" not in spoken
    assert spoken == "bold"


def test_code_fence_split_across_chunks_is_dropped():
    san = st.SpeechTextSanitizer()
    a = san.feed("Intro.\n```py\nprint(")
    b = san.feed("'x')\n```\nOutro.")
    tail = san.flush()
    spoken = st.prepare_speech_text(
        " ".join(p.text for p in (a, b, tail) if p.text)
    )
    assert "print" not in spoken
    assert "```" not in spoken
    assert "Intro" in spoken and "Outro" in spoken


def test_stage_direction_standalone_is_dropped():
    assert _spoken("*adjusts sunglasses*") == ""
    assert "*" not in _spoken("*nods*")


def test_stage_direction_at_sentence_edge_is_dropped():
    out = _spoken("*adjusts sunglasses* Sure, I can help.")
    assert "adjusts" not in out.lower()
    assert "sunglasses" not in out.lower()
    assert "*" not in out
    assert "Sure" in out and "help" in out
    out2 = _spoken("Hello there. *waves*")
    assert "wave" not in out2.lower()
    assert "Hello there" in out2


def test_in_sentence_emphasis_keeps_words():
    assert _spoken("That is *really* important.") == "That is really important."
    assert _spoken("This is **bold** news.") == "This is bold news."


def test_standalone_json_object_dropped():
    raw = (
        '{"is_duplicate": false, "uuid": null, '
        '"summary": "user asked about the weather"}'
    )
    assert _spoken(raw) == ""
    assert st.looks_like_json_blob(raw) is True


def test_standalone_json_array_dropped():
    assert _spoken('["a", "b"]') == ""


def test_json_blob_beside_prose_keeps_prose():
    raw = (
        '{"is_duplicate": false, "uuid": null, "summary": "x"} '
        "I already told you that."
    )
    out = _spoken(raw)
    assert "is_duplicate" not in out
    assert "uuid" not in out
    assert "I already told you that." in out


def test_json_split_across_chunks_is_dropped():
    san = st.SpeechTextSanitizer()
    a = san.feed('{"is_duplicate": false,')
    b = san.feed(' "uuid": null, "summary": "hi"}')
    tail = san.flush()
    spoken = " ".join(p.text for p in (a, b, tail) if p.text)
    assert spoken.strip() == ""
    assert "duplicate" not in spoken


def test_chunk_emoji_accumulate_in_order():
    san = st.SpeechTextSanitizer()
    a = san.feed("Hi 👍 ")
    b = san.feed("there 🎉")
    assert a.emoji == ("👍",)
    assert b.emoji == ("🎉",)
    assert san.emoji == ("👍", "🎉")
    assert st.last_stripped_emoji() == ("👍", "🎉")
    joined = (a.text + " " + b.text).strip()
    assert "👍" not in joined and "🎉" not in joined
