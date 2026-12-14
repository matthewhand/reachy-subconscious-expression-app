"""A wave hello is an internal cue sent as a user turn. A small model can
restate the cue ("Greet them warmly and ask what they would like to talk
about.") as its reply. That restatement must never be spoken, and dropping it
must be logged loudly rather than silently.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import logging
import pathlib
import sys

import pytest

from reachy_subconscious_expression_app.conversation import directive_echo as de

from test_llm_stream_markdown import LP, _handler, _stub_modules

ROOT = pathlib.Path(__file__).resolve().parents[3]
ORCH = ROOT / "reachy_subconscious_expression_app" / "guardian" / "wave_tracking.py"


def _wave_prompt() -> str:
    tree = ast.parse(ORCH.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and any(
            getattr(t, "id", None) == "WAVE_HELLO_PROMPT" for t in node.targets
        ):
            return ast.literal_eval(node.value)
    raise AssertionError("WAVE_HELLO_PROMPT not found")


ECHO_0825 = "Greet them warmly and ask what they would like to talk about."


@pytest.fixture
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


@pytest.fixture
def wave() -> str:
    # Read lazily: a renamed or missing constant fails this test clearly
    # instead of breaking collection of the whole file.
    return _wave_prompt()


def test_wave_prompt_is_recognised_as_an_internal_cue(wave):
    assert de.internal_directive(wave)


@pytest.mark.parametrize("text", [
    "hello there", "Greet them warmly.", "(hi)", "", None,
])
def test_ordinary_user_text_is_not_a_cue(text):
    assert de.internal_directive(text) is None


@pytest.mark.parametrize("reply", [
    ECHO_0825,
    "Greet them warmly in one short sentence.",
    "Someone just waved at you to start a conversation.",
    "<the cue itself>",
])
def test_restated_cue_is_detected(reply, wave):
    if reply == "<the cue itself>":
        reply = wave
    assert de.restates_directive(reply, de.internal_directive(wave))


def test_third_person_restatement_caught_even_if_cue_has_no_pronoun():
    cue = de.internal_directive(
        "(A visitor waved. Say hello warmly and ask what topic interests the visitor.)")
    reply = "They waved, say hello warmly and ask what topic interests them."
    assert de.restates_directive(reply, cue)


@pytest.mark.parametrize("reply", [
    "Hi there, it's lovely to see you!",
    "What would you like to talk about?",
    "Hello! What would you like to chat about today?",
    "Thanks for the wave!",
    "Hey.",
])
def test_real_greetings_are_not_flagged(reply, wave):
    assert not de.restates_directive(reply, de.internal_directive(wave))


async def _run_worker(h, items, directive):
    spoken: list[str] = []

    async def _rec(sentence, gen=None):
        spoken.append(sentence)

    h._stream_tts_sentence = _rec
    q: asyncio.Queue = asyncio.Queue()
    for item in items:
        q.put_nowait(item)
    q.put_nowait(None)
    await h._tts_worker(q, directive=directive)
    return spoken


@pytest.mark.asyncio
async def test_tts_worker_drops_restated_cue_and_warns(lp, caplog, wave):
    h = _handler(lp)
    caplog.set_level(logging.WARNING)
    spoken = await _run_worker(
        h, ["Hi there!", ECHO_0825], de.internal_directive(wave))
    assert spoken == ["Hi there!"]
    assert any("internal cue" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


@pytest.mark.asyncio
async def test_tts_worker_speaks_everything_without_a_cue(lp):
    h = _handler(lp)
    spoken = await _run_worker(h, ["Hi there!", ECHO_0825], None)
    assert spoken == ["Hi there!", ECHO_0825]


@pytest.mark.asyncio
async def test_turn_passes_the_cue_to_the_tts_worker(lp, wave):
    h = _handler(lp)
    seen: dict = {}

    async def _spy(queue, gen=None, directive=None):
        seen["directive"] = directive
        while await queue.get() is not None:
            pass


    h._tts_worker = _spy
    task = asyncio.create_task(h._run_llm_and_tts(wave))
    for _ in range(50):
        await asyncio.sleep(0.01)
        if "directive" in seen:
            break
    task.cancel()
    try:
        await task
    except BaseException:
        pass
    assert seen.get("directive") == de.internal_directive(wave)
