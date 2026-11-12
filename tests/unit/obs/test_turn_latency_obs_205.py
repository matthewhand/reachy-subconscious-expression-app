"""Issue #205: TurnLatency pushes one Health-ring row per turn."""
from __future__ import annotations

import pytest

pytest.importorskip("fastrtc")
pytest.importorskip("reachy_mini_conversation_app")

from reachy_subconscious_expression_app.conversation.local_pipeline import TurnLatency  # noqa: E402
from reachy_subconscious_expression_app.core import obs_status as obs  # noqa: E402


@pytest.fixture(autouse=True)
def _clean():
    obs.reset_for_tests()
    yield
    obs.reset_for_tests()


def test_turn_latency_records_once_with_error():
    clock = iter([10.0, 10.4, 11.0])
    lat = TurnLatency(lambda: next(clock))
    lat.preview = "turn the lights on"
    lat.mark_stt("whisper")
    lat.note_error("chat model unavailable")
    lat.record_obs()
    lat.record_obs()
    turns = obs.snapshot()["turns"]
    assert len(turns) == 1 and turns[0]["error"] == "chat model unavailable"
    assert turns[0]["heard"] == "turn the lights on" and turns[0]["stt_s"] == 0.4
