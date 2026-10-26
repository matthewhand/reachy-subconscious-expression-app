"""REQ: text-form tool calls are never spoken, even split across stream chunks.

Fragments are the exact lines found in the hub speech history: the LLM wrote
a Qwen-style XML tool call as plain content, so ``<tool_call>``,
``<function=run_tool>``, ``</parameter>`` and the tool name / JSON args were
sent to TTS line by line. Emoji stay on the side channel (mood signal).
"""

from __future__ import annotations

import random

import pytest

from reachy_subconscious_expression_app.tts import speech_text as st

LEAK = (
    "Okay.\n<tool_call>\n<function=run_tool>\n<parameter=args>\n{\"percent\":\n30}\n"
    "</parameter>\n<parameter=name>\nset_volume_preference\n</parameter>\n</function>\n"
    "</tool_call>\nVolume is 30 percent. 😊"
)
BANNED = ("<", ">", "tool_call", "function", "parameter", "run_tool",
          "set_volume_preference", "percent\"", "{", "}")


@pytest.fixture(autouse=True)
def _reset_side_channel():
    st.reset_stripped_emoji()
    yield
    st.reset_stripped_emoji()


def _words(text: str) -> list[str]:
    return [w.strip(",") for w in text.split() if w.strip(",")]


def _assert_clean(text: str) -> None:
    for b in BANNED:
        assert b not in text, (b, text)


def _stream(chunks: list[str]) -> str:
    san = st.SpeechTextSanitizer()
    out = [san.feed(c).text for c in chunks]
    out.append(san.flush().text)
    return "".join(out)


def test_whole_leak_drops_tool_call_and_keeps_reply():
    out = st.prepare_speech_text(LEAK)
    _assert_clean(out)
    assert _words(out) == ["Okay.", "Volume", "is", "30", "percent."]
    assert st.last_stripped_emoji() == ("😊",)


@pytest.mark.parametrize("frag", [
    "<tool_call>", "</tool_call>", "<function=run_tool>", "</function>",
    "<parameter=args>", "<parameter=name>", "</parameter>",
])
def test_each_exact_fragment_alone_is_silent(frag):
    assert st.prepare_speech_text(frag) == ""
    assert _stream([frag]).strip(" ,") == ""


@pytest.mark.parametrize("parts", [
    ["</para", "meter>"],
    ["<func", "tion=run_", "tool>"],
    ["Hi ", "<", "tool_", "call", ">\n<function=run_tool>\nset_mode\n</function>\n</tool_call> there."],
])
def test_fragments_split_across_chunks(parts):
    _assert_clean(_stream(parts))


@pytest.mark.parametrize("seed", range(20))
def test_leak_random_chunking(seed):
    rng = random.Random(seed)
    chunks, i = [], 0
    while i < len(LEAK):
        n = rng.randint(1, 6)
        chunks.append(LEAK[i:i + n])
        i += n
    out = _stream(chunks)
    _assert_clean(out)
    assert _words(out) == ["Okay.", "Volume", "is", "30", "percent."]


def test_line_chunks_like_the_sentence_splitter():
    # The local pipeline splits on newlines, so each line arrives alone.
    out = _stream([line + "\n" for line in LEAK.split("\n")])
    _assert_clean(out)
    assert _words(out) == ["Okay.", "Volume", "is", "30", "percent."]


def test_json_tool_call_block_dropped():
    out = st.prepare_speech_text(
        'Sure. <tool_call>{"name": "set_mode", "arguments": {"mode": "normal"}}</tool_call> Done.'
    )
    assert _words(out) == ["Sure.", "Done."]


def test_unclosed_tool_call_dropped_on_flush():
    san = st.SpeechTextSanitizer()
    out = san.feed("Fine.\n<tool_call>\n<function=run_tool>\n<parameter=name>\nget_current_datetime").text
    out += san.flush().text
    assert _words(out) == ["Fine."]


def test_think_block_dropped():
    assert st.prepare_speech_text("<think>plan the reply</think>Hello.") == "Hello."


def test_plain_prose_with_function_word_kept():
    assert st.prepare_speech_text("That function works fine.") == "That function works fine."


def test_discard_open_tool_block_keeps_followup_speakable():
    san = st.SpeechTextSanitizer()
    out = san.feed("One sec.\n<tool_call>\n<function=run_tool>\n").text
    san.discard_open_tool_block()
    out += san.feed("It is noon.").text + san.flush().text
    _assert_clean(out)
    assert "It is noon." in out

