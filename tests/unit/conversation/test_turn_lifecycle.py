"""Shared turn lifecycle starts/stops the think cue for every voice_mode."""
from __future__ import annotations

import importlib
import sys
import types

import pytest

from reachy_subconscious_expression_app.conversation import turn_lifecycle as tl
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import live_contracts as lc
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us
from reachy_subconscious_expression_app.expression import think_cue as tc
from reachy_subconscious_expression_app.subconscious import motor_state as ms

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian.json"))
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "0")
    monkeypatch.setenv("REACHY_DESIRES_PATH", str(tmp_path / "desires.jsonl"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("lan")
    us.set_value("think_cue_lan", "motion")
    lc.write_guardian_state("LISTENING", statue=False)
    ms.write_state({"motors_at_rest": False})
    tc.reset_for_tests()
    yield
    tc.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


@pytest.mark.parametrize("mode", list(vm.MODES))
def test_end_of_speech_starts_cue_for_every_voice_mode(mode):
    us.set_value("voice_mode", mode)
    assert vm.current() == mode
    queued = []
    tc.set_enqueue(queued.append)
    assert tl.note_end_of_speech() is True
    assert tc.is_active() is True
    assert queued and queued[0].primitives == [tc.THINK_HEAD_PRIMITIVE]


@pytest.mark.parametrize("mode", list(vm.MODES))
def test_first_audio_and_cancel_stop_cue_for_every_voice_mode(mode):
    us.set_value("voice_mode", mode)
    queued = []
    tc.set_enqueue(queued.append)
    tl.note_end_of_speech()
    tc.consume_head_target()
    tl.note_first_audio()
    assert tc.is_active() is False
    assert tc.pending_head_target().phase == "leave"

    tl.note_end_of_speech()
    tc.consume_head_target()
    tl.note_turn_cancelled("barge-in")
    assert tc.is_active() is False
    assert tc.pending_head_target().phase == "leave"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        return
    except Exception:
        pass
    fr = types.ModuleType("fastrtc")

    class AdditionalOutputs:
        def __init__(self, *a, **k):
            self.args = a

    fr.AdditionalOutputs = AdditionalOutputs
    root = types.ModuleType("reachy_mini_conversation_app")
    ch = types.ModuleType("reachy_mini_conversation_app.conversation_handler")

    class ConversationHandler:
        def __init__(self, *a, **k):
            pass

    ch.ConversationHandler = ConversationHandler
    ch.AudioFrame = ch.HandlerOutput = ch.QueueItem = object
    tools = types.ModuleType("reachy_mini_conversation_app.tools")
    ct = types.ModuleType("reachy_mini_conversation_app.tools.core_tools")
    ct.ToolDependencies = object
    ct.ALL_TOOLS = {}
    ct.ALL_TOOL_SPECS = []
    for name, mod in (
        ("fastrtc", fr),
        ("reachy_mini_conversation_app", root),
        ("reachy_mini_conversation_app.conversation_handler", ch),
        ("reachy_mini_conversation_app.tools", tools),
        ("reachy_mini_conversation_app.tools.core_tools", ct),
    ):
        monkeypatch.setitem(sys.modules, name, mod)


@pytest.fixture
def lp_mod(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


@pytest.mark.asyncio
async def test_pipeline_start_audio_turn_uses_shared_lifecycle(lp_mod, monkeypatch):
    h = lp_mod.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )

    async def _noop(_audio):
        return None

    monkeypatch.setattr(h, "_process_turn", _noop)
    notes = []
    monkeypatch.setattr(
        "reachy_subconscious_expression_app.conversation.turn_lifecycle.note_end_of_speech",
        lambda *a, **k: notes.append(True) or True,
    )
    h._start_audio_turn(b"\x00\x00" * 320, None)
    assert notes == [True]
    task = h._current_turn_task
    if task is not None:
        await task
