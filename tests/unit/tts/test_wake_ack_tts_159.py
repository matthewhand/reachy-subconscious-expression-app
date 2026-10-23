"""Issue #159 — wake acks and fixed fallback lines use configured network TTS.

TDD: cache is built with LOCAL_TTS_MODEL / REACHY_TTS_NETWORK_MODEL and
REACHY_TTS_NETWORK_SEED; Piper only on network failure; rebuild on config
change; fallback lines go through the hub engine, not a hardcoded Piper voice.
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import sys
import types

import httpx
import pytest

from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.guardian.orchestrator import (
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.tts import engines as eng
from reachy_subconscious_expression_app.tts import network_config
from reachy_subconscious_expression_app.tts import wake_cache as wc


class RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []
        self._active = False

    def start(self) -> None:
        self.events.append("start")
        self._active = True

    def stop(self) -> None:
        self.events.append("stop")
        self._active = False

    def is_active(self) -> bool:
        return self._active


def _guardian(queue):
    g = Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=queue,
        conscious=RecordingHook(),
    )
    g._spawn_subconscious = lambda: None
    return g


@pytest.fixture(autouse=True)
def _isolated_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(wc, "CACHE_DIR", tmp_path / "wake")
    wc._WAKE_GREETING_CACHE.clear()
    yield
    wc._WAKE_GREETING_CACHE.clear()


# ---- config fingerprint -------------------------------------------------


def test_ack_fingerprint_uses_configured_model_and_seed(monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv("LOCAL_TTS_MODEL", "ignored-when-network-set")
    monkeypatch.setenv(network_config.SEED_ENV, "11")
    monkeypatch.setenv(network_config.VOICE_ENV, "reachy-breeze")
    fp = wc.ack_config_fingerprint()
    assert "sanotts" in fp
    assert "11" in fp
    assert "reachy-breeze" in fp
    assert "en_US-lessac" not in fp
    assert "piper" not in fp


def test_ack_fingerprint_local_model_alias(monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.delenv("REACHY_TTS_NETWORK_MODEL", raising=False)
    monkeypatch.setenv("LOCAL_TTS_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "7")
    fp = wc.ack_config_fingerprint()
    assert "sanotts" in fp


def test_ack_fingerprint_rebuilds_when_seed_changes(monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "7")
    a = wc.ack_config_fingerprint()
    monkeypatch.setenv(network_config.SEED_ENV, "99")
    b = wc.ack_config_fingerprint()
    assert a != b
    assert wc.ack_config_changed(a) is True
    assert wc.ack_config_changed(b) is False


# ---- prebuild engine choice ---------------------------------------------


def test_prebuild_uses_network_engine_not_hardcoded_piper(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "11")
    monkeypatch.setenv(network_config.VOICE_ENV, "reachy-breeze")
    seen: list[str | None] = []
    voices: list[str | None] = []

    class _Net:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            voices.append(voice)
            out = tmp_path / "n.wav"
            out.write_bytes(b"RIFF")
            return out

    def fake_get_engine(override=None):
        seen.append(override)
        return ("network", _Net())

    monkeypatch.setattr(eng, "get_engine", fake_get_engine)
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._schedule_wake_ack_retry = lambda: None
    g._prebuild_wake_cache_worker()
    assert seen
    assert seen[0] == "network"
    from reachy_subconscious_expression_app.guardian.wake_models import WAKE_GREETINGS
    greet_voices = voices[:len(WAKE_GREETINGS)]
    assert greet_voices
    assert all(v and not str(v).startswith("en_US-") for v in greet_voices)
    src = inspect.getsource(Guardian._prebuild_wake_cache_worker)
    assert "en_US-lessac-low" not in src


def test_prebuild_falls_back_to_piper_only_on_network_failure(
        tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    used: list[str] = []

    class _Net:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            used.append("network")
            return None

    class _Piper:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            used.append("piper")
            out = tmp_path / f"p-{len(used)}.wav"
            out.write_bytes(b"RIFF")
            return out

    def fake_get_engine(override=None):
        if override == "network":
            return ("network", _Net())
        return ("piper", _Piper())

    monkeypatch.setattr(eng, "get_engine", fake_get_engine)
    scheduled: list[int] = []
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._schedule_wake_ack_retry = lambda: scheduled.append(1)
    with caplog.at_level(logging.INFO):
        g._prebuild_wake_cache_worker()
    assert "network" in used
    assert "piper" in used
    blob = " ".join(r.message for r in caplog.records).lower()
    assert "piper" in blob
    assert scheduled, "network failure should retry in the background"
    from reachy_subconscious_expression_app.guardian.wake_models import WAKE_GREETINGS
    net_voice = eng.resolve_announce_voice(engine_id="network", explicit=None)
    assert wc.get_cached_wav(WAKE_GREETINGS[0], net_voice) is not None


def test_maybe_resynth_on_model_or_seed_change(tmp_path, monkeypatch):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "7")
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    started: list[str] = []

    class _FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            self.target = target

        def start(self):
            started.append("start")

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.threading.Thread",
        _FakeThread,
    )
    g._last_prebuilt_fp = "network|old|alloy|1"
    g._last_prebuilt_voice = "alloy"
    assert g.maybe_resynth_wake_cache() is True
    assert started
    g._last_prebuilt_fp = wc.ack_config_fingerprint()
    started.clear()
    assert g.maybe_resynth_wake_cache() is False
    assert not started


def test_prebuild_logs_engine_used(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(eng, "network_configured", lambda: True)
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "11")

    class _Net:
        def synthesize_to_wav(self, text, voice=None, instructions=None):
            out = tmp_path / "n.wav"
            out.write_bytes(b"RIFF")
            return out

    monkeypatch.setattr(eng, "get_engine", lambda override=None: ("network", _Net()))
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._schedule_wake_ack_retry = lambda: None
    with caplog.at_level(logging.INFO):
        g._prebuild_wake_cache_worker()
    blob = " ".join(r.message for r in caplog.records).lower()
    assert "engine=network" in blob
    assert "seed=11" in blob or "11" in blob


# ---- fallback lines use network TTS -------------------------------------


LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
        import reachy_mini_conversation_app.tools.core_tools as ct
        if not hasattr(ct, "ToolDependencies"):
            ct.ToolDependencies = object
        return
    except Exception:
        pass

    class AdditionalOutputs:
        def __init__(self, *args, **kwargs):
            self.args = args
            self.kwargs = kwargs

    fr = types.ModuleType("fastrtc")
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
def lp(monkeypatch):
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://llm.test/v1",
        tts_url="http://tts.test/v1/audio/speech",
        stt_url="http://stt.test/v1/audio/transcriptions",
        stt_fallback_url="http://stt-fb.test/v1/audio/transcriptions",
    )


@pytest.mark.asyncio
async def test_thinking_fallback_uses_network_engine(lp, monkeypatch):
    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv("LOCAL_TTS_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "11")
    monkeypatch.setenv("LOCAL_LLM_FIRST_CONTENT_S", "0.05")
    monkeypatch.setenv("LOCAL_LLM_STREAM_DEADLINE_S", "0.1")
    h = _handler(lp)
    spoken: list[str] = []
    targets: list = []

    async def spy(sentence, gen=None, target=None):
        spoken.append(sentence)
        targets.append(target)

    h._stream_tts_to = spy

    class _Boom:
        is_closed = False

        def stream(self, method, url, **kwargs):
            raise httpx.ConnectError("refused")

    h._http_client = _Boom()
    await h._run_llm_and_tts("hello")
    assert any("trouble thinking" in s.lower() for s in spoken)
    assert targets
    t = targets[0]
    assert t.provider != "piper"
    assert t.model == "sanotts"
    assert t.seed == 11


@pytest.mark.asyncio
async def test_sleep_fallback_uses_network_engine(lp, tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_mode_tool as cmt
    from reachy_subconscious_expression_app.conscious.conv_mode_tool import SetModeTool
    from reachy_subconscious_expression_app.core import live_contracts

    monkeypatch.setenv("REACHY_TTS_NETWORK_MODEL", "sanotts")
    monkeypatch.setenv(network_config.SEED_ENV, "11")
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "req.txt"))
    monkeypatch.delenv("REACHY_SLEEP_LOCK", raising=False)
    import reachy_mini_conversation_app.tools.core_tools as core
    saved = (dict(getattr(core, "ALL_TOOLS", {})),
             list(getattr(core, "ALL_TOOL_SPECS", [])))
    tool = SetModeTool()
    core.ALL_TOOLS = {tool.name: tool}
    core.ALL_TOOL_SPECS = [tool.spec()]
    try:
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "please rest"}]
        spoken: list[str] = []
        targets: list = []

        async def spy(sentence, gen=None, target=None):
            spoken.append(sentence)
            targets.append(target)
            h._note_tts_queued(int(0.2 * 16000), 16000)

        h._stream_tts_to = spy

        def _sse(obj):
            return "data: " + json.dumps(obj)

        first = [
            _sse({"choices": [{"delta": {"tool_calls": [{
                "index": 0, "id": "call_sleep", "type": "function",
                "function": {"name": "set_mode",
                             "arguments": '{"mode":"sleep"}'},
            }]}}]}),
            _sse({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}),
            "data: [DONE]",
        ]

        class _FakeLLM:
            status_code = 200

            def __init__(self, lines, status_code=200):
                self._lines = lines
                self.status_code = status_code

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            async def aread(self):
                return b"nope"

            async def aiter_lines(self):
                for line in self._lines:
                    yield line

        class _Rec:
            is_closed = False
            _n = 0

            def stream(self, method, url, **kwargs):
                if "chat/completions" in str(url):
                    self._n += 1
                    if self._n == 1:
                        return _FakeLLM(first)
                    return _FakeLLM([], status_code=400)
                raise AssertionError("fallback must go through _stream_tts_to")

        h._http_client = _Rec()
        await h._run_llm_and_tts("please rest")
        assert any("sleep" in s.lower() for s in spoken)
        assert targets
        t = targets[0]
        assert t.model == "sanotts"
        assert t.seed == 11
        got = live_contracts.drain_guardian_requests(
            live_contracts.guardian_request_file())
        assert got and got[0][0] == live_contracts.VERB_SLEEP
    finally:
        core.ALL_TOOLS, core.ALL_TOOL_SPECS = saved
        cmt.defer_mode_writes(False)


def test_quiet_hours_untouched_by_ack_prebuild():
    src = inspect.getsource(Guardian._prebuild_wake_cache_worker)
    assert "quiet" not in src.lower()
    assert "night_volume" not in src.lower()
    assert "volume" not in src.lower()


def test_wake_ack_retries_run_one_after_another_up_to_three(tmp_path, monkeypatch):
    """An in-flight retry must queue the next, not drop it (cap still 3)."""
    import reachy_subconscious_expression_app.guardian.orchestrator as gmod

    started: list[int] = []
    runners: list = []

    class _FakeThread:
        def __init__(self, target=None, name=None, daemon=None):
            self.target = target

        def start(self):
            started.append(1)
            runners.append(self.target)

    monkeypatch.setattr(gmod.threading, "Thread", _FakeThread)
    monkeypatch.setattr(gmod.time, "sleep", lambda *a, **k: None)
    queue = DesiresQueue(path=tmp_path / "desires.jsonl")
    g = _guardian(queue)
    g._wake_ack_network_retries = 0
    g._wake_ack_retry_pending = False
    g._prebuild_wake_cache_worker = lambda: g._schedule_wake_ack_retry()

    g._schedule_wake_ack_retry()
    assert len(started) == 1
    assert g._wake_ack_network_retries == 1
    runners[0]()
    assert len(started) == 2
    assert g._wake_ack_network_retries == 2
    runners[1]()
    assert len(started) == 3
    assert g._wake_ack_network_retries == 3
    runners[2]()
    assert len(started) == 3
