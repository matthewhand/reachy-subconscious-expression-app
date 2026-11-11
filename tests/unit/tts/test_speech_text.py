"""Speech-text sanitizer: strip markdown before TTS; keep emoji as a side channel.

Spoken text must contain no markdown markers and no emoji. Removed emoji are
returned in order so expression can consume them later — this suite never
imports motion / mood writers.
"""

from __future__ import annotations

import inspect
import re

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

def _streamed(*chunks: str) -> str:
    """Join SpeechTextSanitizer output the way the LLM stream joins tokens."""
    san = st.SpeechTextSanitizer()
    parts = [san.feed(c) for c in chunks]
    parts.append(san.flush())
    return "".join(p.text for p in parts)


def test_bold_split_across_chunks_does_not_speak_markers():
    spoken = st.prepare_speech_text(_streamed("Hello **wor", "ld** there."))
    assert "*" not in spoken
    assert "Hello" in spoken and "world" in spoken and "there" in spoken


def test_link_split_across_chunks_keeps_label():
    spoken = st.prepare_speech_text(
        _streamed("See [the", " docs](https://example.com/x) now.")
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
    spoken = st.prepare_speech_text(_streamed("Hello *", "*world**"))
    assert "*" not in spoken
    assert "Hello" in spoken and "world" in spoken
    assert b.text == "" or "*" not in b.text


def test_star_then_star_bold_across_stream_chunks():
    """LLM often emits '*' then '*bold**' — both layers must not say 'asterisk'."""
    spoken = _streamed("*", "*bold**")
    assert "*" not in spoken
    assert spoken == st.sanitize_speech_text("**bold**").text
    assert spoken == "bold"


def test_code_fence_split_across_chunks_is_dropped():
    spoken = st.prepare_speech_text(
        _streamed("Intro.\n```py\nprint(", "'x')\n```\nOutro.")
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
    tail = san.flush()
    assert a.emoji == ("👍",)
    # Trailing emoji is held so a following VS16 can attach.
    assert b.emoji == ()
    assert tail.emoji == ("🎉",)
    assert san.emoji == ("👍", "🎉")
    assert st.last_stripped_emoji() == ("👍", "🎉")
    joined = a.text + b.text + tail.text
    assert "👍" not in joined and "🎉" not in joined
    assert "Hi" in joined and "there" in joined


def test_stream_preserves_token_edge_whitespace_byte_identical():
    """Real SSE tokens are 'Hello', ' there', ' how' — do not strip the lead space."""
    chunks = ["Hello", " there", ",", " how", " are", " you?", " I", " am", " fine."]
    streamed = _streamed(*chunks)
    whole = st.sanitize_speech_text("".join(chunks)).text
    assert streamed == whole
    assert streamed == "Hello there, how are you? I am fine."
    assert "Hellothere" not in streamed


def test_stream_split_https_url_matches_whole():
    """SSE often splits ' https' + '://' + host; do not read the URL aloud."""
    _assert_stream_matches_whole(
        ["Go to", " https", "://", "example", ".com", "/x", " today."],
        "Go to link today.",
    )


def test_stream_split_www_url_matches_whole():
    _assert_stream_matches_whole(
        ["Go to", " www", ".example", ".com", " today."],
        "Go to link today.",
    )


def test_stream_split_code_fence_partial_ticks_does_not_leak():
    chunks = [" ``", "`python", "\n", "print", "(1)", "\n", "```"]
    streamed = _assert_stream_matches_whole(
        chunks, st.sanitize_speech_text("".join(chunks)).text,
    )
    assert "print" not in streamed
    assert "`" not in streamed


def test_stream_split_strike_does_not_leave_tilde():
    streamed = _assert_stream_matches_whole(["~~", "struck", "~~"], "struck")
    assert "~" not in streamed


def test_stream_double_newline_no_extra_pause():
    streamed = _assert_stream_matches_whole(
        ["Hello", "\n", "\n", "friend"],
        "Hello friend",
    )
    assert streamed.count(",") == 0


@pytest.mark.parametrize("marker", ["`", "~~"])
def test_unclosed_inline_marker_does_not_stall_speech(marker):
    sanitizer = st.SpeechTextSanitizer()
    sanitizer.feed("Say " + marker)
    result = sanitizer.feed("ordinary words " * 100)
    assert result.text.count("ordinary words") == 100


def test_stream_split_emoji_variation_selector():
    chunks = ["Wave", " ❤", "️", " now."]
    streamed = _assert_stream_matches_whole(
        chunks, st.sanitize_speech_text("".join(chunks)).text,
    )
    assert "\ufe0f" not in streamed
    assert "❤" not in streamed
    assert "Wave" in streamed and "now" in streamed


def test_stream_single_character_tokens_byte_identical():
    """Per-character and every 2-way split must match whole-text sanitize."""
    for raw in _STREAM_SAMPLES:
        whole = st.sanitize_speech_text(raw).text
        assert _streamed(*list(raw)) == whole, raw
        for i in range(1, len(raw)):
            streamed = _streamed(raw[:i], raw[i:])
            assert streamed == whole, (raw, i, streamed, whole)


def test_stream_star_bold_splits_byte_identical():
    chunks = ["*", "*bold", "**"]
    streamed = _streamed(*chunks)
    whole = st.sanitize_speech_text("".join(chunks)).text
    assert streamed == whole
    assert streamed == "bold"
    assert "*" not in streamed


def test_triple_star_complete_keeps_words():
    assert _spoken("This is ***bold-italic*** news.") == "This is bold-italic news."


def test_double_star_text_triple_star_keeps_words():
    assert _spoken("See **text*** now.") == "See text now."
    assert "*" not in _spoken("**text***")
    assert _spoken("**text***") == "text"


def test_triple_star_split_across_chunks_matches_whole():
    chunks = ["This is ***bold", "-italic*** news."]
    streamed = _streamed(*chunks)
    whole = st.sanitize_speech_text("".join(chunks)).text
    assert streamed == whole
    assert streamed == "This is bold-italic news."
    assert "*" not in streamed


def test_two_adjacent_stage_directions_both_dropped():
    """Second *...* must see the cleaned prefix, not the original first span."""
    out = _spoken("Sure *adjusts sunglasses* *waves*")
    assert "adjusts" not in out.lower()
    assert "sunglasses" not in out.lower()
    assert "wave" not in out.lower()
    assert "*" not in out
    assert out.startswith("Sure")


def test_two_stage_directions_around_prose():
    out = _spoken("*waves* Hello there. *nods*")
    assert "wave" not in out.lower()
    assert "nod" not in out.lower()
    assert "Hello there" in out
    assert "*" not in out


def test_nested_json_split_across_chunks_is_dropped():
    streamed = _streamed(
        '{"is_duplicate": false, "nested": {"x":',
        " 1}}",
    )
    assert streamed.strip() == ""
    assert "duplicate" not in streamed
    assert "nested" not in streamed


def test_malformed_brace_run_in_prose_is_kept():
    out = _spoken("Cost is {approx 3} dollars")
    assert "Cost is" in out and "dollars" in out
    assert "approx 3" in out
    assert "{" in out or "approx" in out


def _assert_stream_matches_whole(chunks: list[str], expected: str) -> str:
    streamed = _streamed(*chunks)
    whole = st.sanitize_speech_text("".join(chunks)).text
    assert streamed == whole
    assert streamed == expected
    return streamed


def test_stream_inline_italic_does_not_glue_next_word():
    _assert_stream_matches_whole(
        ["I", " *really*", " like", " it."],
        "I really like it.",
    )


def test_stream_times_asterisk_not_eaten_as_bullet():
    _assert_stream_matches_whole(
        ["3", " *", " 4", " is", " 12"],
        "3 times 4 is 12",
    )


def test_stream_gt_not_eaten_as_blockquote():
    _assert_stream_matches_whole(
        ["Is", " 4", " >", " 3", "?"],
        "Is 4 > 3?",
    )


def test_stream_hash_not_eaten_as_header():
    _assert_stream_matches_whole(
        ["Ranked", " #", "1", " today"],
        "Ranked #1 today",
    )


def test_stream_split_stage_direction_is_dropped():
    streamed = _assert_stream_matches_whole(
        ["Sure", "!", " *", "adjusts", " sunglasses", "*", " Let", "'s", " go."],
        "Sure! Let's go.",
    )
    assert "adjusts" not in streamed.lower()
    assert "sunglasses" not in streamed.lower()
    assert "*" not in streamed


def test_stream_split_backticks_keep_words():
    streamed = _assert_stream_matches_whole(
        ["Use", " `", "ls", "`", " now."],
        "Use ls now.",
    )
    assert "`" not in streamed


def test_stream_triple_star_keeps_trailing_period():
    assert _streamed("***both***.") == "both."
    assert _streamed("***both***", ".") == "both."
    assert _spoken("***both***.") == "both."


def test_stream_unmatched_brace_in_prose_does_not_hold_forever():
    san = st.SpeechTextSanitizer()
    a = san.feed("Cost is {approx")
    assert "Cost" in a.text
    b = san.feed(" 3} dollars")
    spoken = (a.text + b.text + san.flush().text)
    spoken = st.prepare_speech_text(spoken)
    assert "Cost is" in spoken and "dollars" in spoken
    assert "approx" in spoken


def test_stream_last_bullet_keeps_space_at_flush():
    _assert_stream_matches_whole(
        ["* item one\n", "* item two"],
        "item one, item two",
    )


def test_stream_dash_list_marker_as_own_token():
    _assert_stream_matches_whole(
        ["-", " a", "\n", "-", " b"],
        "a, b",
    )


def test_stream_numbered_list_marker_as_own_token():
    _assert_stream_matches_whole(
        ["1.", " a", "\n", "2.", " b"],
        "a, b",
    )


def test_stream_star_between_letters_matches_whole():
    _assert_stream_matches_whole(
        ["I", "*", "m", " fine"],
        st.sanitize_speech_text("I*m fine").text,
    )


def _boundary_tokens(text: str) -> list[str]:
    return [p for p in re.split(r"(\s+)", text) if p]


_STREAM_SAMPLES = (
    "Hello there, I'm Reachy.",
    "* item one\n* item two",
    "- a\n- b",
    "1. a\n2. b",
    "I*m fine",
    "I *really* like it.",
    "3 * 4 is 12",
    "Is 4 > 3?",
    "Ranked #1 today",
    "Sure! *adjusts sunglasses* Let's go.",
    "Use `ls` now.",
    "***both***.",
    "This is **bold** and *italic* text.",
    "See [the docs](https://example.com) now.",
    "Go to https://example.com/x today.",
    "Visit www.example.com later.",
    "Here is a snippet.\n```python\nprint(1)\n```\nDone.",
    "Use ~~struck~~ text.",
    "Hello\n\nfriend",
    "Wave ❤️ please",
    "hello_world and foo_bar",
    "Email me at user@example.com please.",
    "# Hello\nNext",
    "> quoted thought",
    "Don't worry: it's fine, isn't it?",
    "- apples\n- oranges\n1. first\n2. second",
    "Call `speak` then rest.",
)


def test_stream_matches_whole_at_token_and_char_boundaries():
    for raw in _STREAM_SAMPLES:
        whole = st.sanitize_speech_text(raw).text
        assert _streamed(*_boundary_tokens(raw)) == whole, raw
        assert _streamed(*list(raw)) == whole, raw
