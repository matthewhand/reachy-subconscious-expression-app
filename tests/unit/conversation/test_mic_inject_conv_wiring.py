"""Injected clips reach the conversation input: VAD/STT and the Pipecat feed."""

import numpy as np
import pytest

pytest.importorskip("fastrtc")
pytest.importorskip("reachy_mini_conversation_app")

from reachy_subconscious_expression_app.audio import mic_inject as mi
from reachy_subconscious_expression_app.conversation.local_pipeline import (
    LocalPipelineHandler,
)


class _Spy:
    def __init__(self, value):
        self.value = value
        self.calls = []

    def mix(self, consumer, block):
        self.calls.append((consumer, len(block), block.dtype))
        out = np.array(block, copy=True)
        out[:] = self.value
        return out


@pytest.fixture
def spy(monkeypatch):
    s = _Spy(1234)
    monkeypatch.setattr(mi, "_singleton", s)
    yield s
    mi.reset_for_tests()


@pytest.mark.asyncio
async def test_conversation_receive_feeds_injected_audio_to_vad_and_pipecat(
    spy, monkeypatch
):
    deps = type("D", (), {"head_wobbler": None, "movement_manager": None})()
    h = LocalPipelineHandler(
        deps=deps, vad_mode=2, silence_duration_s=0.1, rms_threshold=100.0
    )
    h.vad = None
    h._voice_session = type("S", (), {"path": "pipecat"})()
    fed, vad = [], []
    from reachy_subconscious_expression_app.conversation import pipecat_client

    monkeypatch.setattr(pipecat_client, "feed", lambda b: fed.append(b))
    real = h._detect_speech
    monkeypatch.setattr(h, "_detect_speech", lambda c: (vad.append(c), real(c))[1])
    await h.receive((16000, np.zeros(640, dtype=np.float32)))
    assert spy.calls and spy.calls[0][0] == "conv"
    assert fed and all((np.frombuffer(b, np.int16) == 1234).all() for b in fed)
    assert vad and all((np.frombuffer(c, np.int16) == 1234).all() for c in vad)


@pytest.mark.asyncio
async def test_disabled_injection_leaves_conversation_audio_untouched(monkeypatch):
    monkeypatch.delenv(mi.ENV_DIR, raising=False)
    mi.reset_for_tests()
    deps = type("D", (), {"head_wobbler": None, "movement_manager": None})()
    h = LocalPipelineHandler(
        deps=deps, vad_mode=2, silence_duration_s=0.1, rms_threshold=100.0
    )
    h.vad = None
    vad = []
    monkeypatch.setattr(h, "_detect_speech", lambda c: (vad.append(c), False)[1])
    await h.receive((16000, np.full(640, 7, dtype=np.int16)))
    assert vad and all((np.frombuffer(c, np.int16) == 7).all() for c in vad)
