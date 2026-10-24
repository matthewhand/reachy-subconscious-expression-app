"""processing_scope gates on the live chat pipeline (TDD)."""

from __future__ import annotations

import asyncio
import importlib
import json
import socket
import sys
import types

import pytest

from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us

LP = "reachy_subconscious_expression_app.conversation.local_pipeline"


def _stub_modules(monkeypatch):
    try:
        import fastrtc  # noqa: F401
        import reachy_mini_conversation_app.conversation_handler  # noqa: F401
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
def lp(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.reset_unavailable_notice()
    _stub_modules(monkeypatch)
    monkeypatch.delitem(sys.modules, LP, raising=False)
    mod = importlib.import_module(LP)
    yield mod
    sys.modules.pop(LP, None)
    us._cache["key"] = None
    ps.reset_unavailable_notice()


def _handler(lp):
    return lp.LocalPipelineHandler(
        deps=None, llm_url="http://127.0.0.1:9/v1",
        tts_url="http://127.0.0.1:9/v1/audio/speech",
        stt_url="http://127.0.0.1:9/v1/audio/transcriptions",
        stt_fallback_url="http://127.0.0.1:9/v1/audio/transcriptions",
    )


class _FakeTTS:
    status_code = 200
    headers = {"content-type": "application/octet-stream"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_bytes(self):
        yield b"\x00\x00" * 32


class _FakeLLM:
    status_code = 200
    headers = {"x-litellm-model-id": "test-model-id"}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def aiter_lines(self):
        yield "data: " + json.dumps({"choices": [{"delta": {"content": "Hi."}}]})
        yield "data: [DONE]"


@pytest.mark.asyncio
async def test_device_scope_skips_remote_stt(lp, monkeypatch):
    from reachy_subconscious_expression_app.conversation import onboard_stt
    ps.set_scope("device")
    assert onboard_stt.stt_mode() == "onboard"
    h = _handler(lp)
    called = []

    async def boom(*a, **k):
        called.append("remote")
        return "should-not"

    monkeypatch.setattr(h, "_transcribe_remote", boom)

    async def onboard(*a, **k):
        return "hello onboard"

    monkeypatch.setattr(h, "_transcribe_onboard", onboard)
    pcm = (b"\x00\x40" * 1600)
    text = await h._transcribe_audio(h._pcm_to_wav(pcm))
    assert called == []
    assert text == "hello onboard"


@pytest.mark.asyncio
async def test_device_scope_llm_does_not_open_sockets(lp, monkeypatch):
    ps.set_scope("device")
    h = _handler(lp)
    hits = []

    def boom(*a, **k):
        hits.append("socket")
        raise AssertionError("device chat must not connect")

    monkeypatch.setattr(socket, "create_connection", boom)

    class _Rec:
        is_closed = False

        def stream(self, *a, **k):
            hits.append("http")
            raise AssertionError("device chat must not HTTP")

    h._http_client = _Rec()
    spoken = []

    async def spy(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = spy
    ok = await h._run_llm_and_tts("hello there friend")
    assert ok is False
    assert hits == []
    assert spoken
    assert "offline" in spoken[0].lower() or "can't chat" in spoken[0].lower()


@pytest.mark.asyncio
async def test_lan_scope_posts_proxy_alias_not_cloud_fallback(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.8-27b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    h = _handler(lp)
    seen = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            seen.append((url, (kwargs.get("json") or {}).get("model")))
            return _FakeLLM()

    h._http_client = _Rec()

    async def spy(sentence, gen=None, target=None):
        return None

    h._stream_tts_to = spy
    await h._run_llm_and_tts("hello there friend")
    models = [m for _, m in seen]
    urls = [u for u, _ in seen]
    assert "gemini-3.5-flash-lite" not in models
    assert "lan" in models
    assert any("litellm.local" in (u or "") for u in urls)


def _install_device_tool_specs(core, extras_names=None):
    extras = []
    names = extras_names or (
        "go_to_sleep", "stop", "set_volume_preference", "set_mode",
        "set_idle_rest_time", "report_settings", "sleep_quiet",
        "set_wake_words", "enter_guard",
    )
    for name in names:
        extras.append({
            "name": name,
            "description": f"long help for {name} " * 20,
            "parameters": {"type": "object", "properties": {}},
        })
    saved_specs = list(getattr(core, "ALL_TOOL_SPECS", []) or [])
    saved_tools = dict(getattr(core, "ALL_TOOLS", {}) or {})
    core.ALL_TOOL_SPECS = saved_specs + extras
    return saved_specs, saved_tools


@pytest.mark.asyncio
async def test_device_request_has_fewer_tools_and_smaller_prompt(lp, monkeypatch):
    from reachy_mini_conversation_app.tools import core_tools as core

    saved_specs, saved_tools = _install_device_tool_specs(core)
    try:
        monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
        monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
        monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
        monkeypatch.setenv("LOCAL_LLM_MODEL", "qwen3.8-27b")
        ps.set_scope("cloud")
        h = _handler(lp)
        cloud_payload = h._llm_request_payload("hello there friend")
        ps.set_scope("device")
        device_payload = h._llm_request_payload("hello there friend")
        cloud_tools = cloud_payload.get("tools") or []
        device_tools = device_payload.get("tools") or []
        cloud_sys = next(m["content"] for m in cloud_payload["messages"] if m["role"] == "system")
        device_sys = next(m["content"] for m in device_payload["messages"] if m["role"] == "system")
        assert len(device_tools) < len(cloud_tools)
        assert len(device_sys) < len(cloud_sys)
        names = {t["function"]["name"] for t in device_tools}
        assert len(names) <= 3
        assert names <= {"go_to_sleep", "set_volume_preference"}
        assert "stop" not in names
        assert "set_mode" not in names
        assert device_payload["max_tokens"] == 60
        assert ps.approx_tokens(device_sys) < 150
    finally:
        core.ALL_TOOL_SPECS = saved_specs
        core.ALL_TOOLS = saved_tools


@pytest.mark.asyncio
async def test_device_payload_tools_before_messages_and_prefix_stable(lp, monkeypatch):
    from reachy_mini_conversation_app.tools import core_tools as core

    saved_specs, saved_tools = _install_device_tool_specs(core)
    try:
        monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
        monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
        ps.set_scope("device")
        h = _handler(lp)
        h.conversation_history = [{"role": "user", "content": "hello there friend"}]
        first = h._llm_request_payload("hello there friend")
        keys = list(first)
        assert "tools" in keys and "messages" in keys
        assert keys.index("tools") < keys.index("messages")
        h.conversation_history = [
            {"role": "user", "content": "hello there friend"},
            {"role": "assistant", "content": "Hi."},
            {"role": "user", "content": "go to sleep"},
        ]
        second = h._llm_request_payload("go to sleep")
        assert list(second).index("tools") < list(second).index("messages")
        assert first["messages"][0] == second["messages"][0]
        assert first["tools"] == second["tools"]
        assert first["messages"][0]["role"] == "system"
        assert json.dumps(first["tools"]) == json.dumps(second["tools"])
        fields = ps.no_think_fields("device")
        assert first.get("reasoning_effort") == "none"
        assert (first.get("chat_template_kwargs") or {}).get("enable_thinking") is False
        assert fields.get("reasoning_effort") == first.get("reasoning_effort")
    finally:
        core.ALL_TOOL_SPECS = saved_specs
        core.ALL_TOOLS = saved_tools


@pytest.mark.asyncio
async def test_device_sleep_words_still_go_to_llm(lp, monkeypatch):
    """Roadmap gap: no transcript keyword matcher for sleep/stop."""
    from reachy_mini_conversation_app.tools import core_tools as core

    saved_specs, saved_tools = _install_device_tool_specs(core)
    try:
        monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
        monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
        ps.set_scope("device")
        h = _handler(lp)
        posted = []
        applied = []

        class _Rec:
            is_closed = False

            def stream(self, method, url, **kwargs):
                posted.append((kwargs.get("json") or {}))
                return _FakeLLM()

        h._http_client = _Rec()

        async def spy_tts(sentence, gen=None, target=None):
            return None

        async def spy_tools(calls):
            applied.extend(calls)

        h._stream_tts_to = spy_tts
        h._stream_tts_sentence = spy_tts
        h._apply_tool_calls = spy_tools
        h.conversation_history = [{"role": "user", "content": "go to sleep"}]
        await h._run_llm_and_tts("go to sleep")
        assert posted, "sleep words must still reach the device LLM"
        assert applied == []
        assert ps.DEVICE_SLEEP_STOP_FAST_PATH is False
    finally:
        core.ALL_TOOL_SPECS = saved_specs
        core.ALL_TOOLS = saved_tools


@pytest.mark.asyncio
async def test_lan_stt_prefers_proxy_then_onboard(lp, monkeypatch):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-lan")
    h = _handler(lp)
    posts = []

    class _Boom:
        is_closed = False

        async def post(self, url, **kwargs):
            posts.append((url, (kwargs.get("data") or {}).get("model")))
            raise lp.httpx.ConnectError("proxy down")

    h._http_client = _Boom()
    onboard = []

    async def local(*a, **k):
        onboard.append("onboard")
        return "[S01] hello"

    monkeypatch.setattr(h, "_transcribe_onboard", local)
    text = await h._transcribe_audio(h._pcm_to_wav(b"\x00\x40" * 1600))
    assert posts and "litellm.local" in posts[0][0]
    assert posts[0][1] == "moss-lan"
    assert onboard == ["onboard"]
    assert "[S01]" in text or "hello" in text


@pytest.mark.asyncio
async def test_lan_stt_proxy_key_only_on_proxy_post(lp, monkeypatch):
    """PR #168 review: the proxy key is not sent to a non-proxy STT URL."""
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-lan")
    monkeypatch.setenv("LOCAL_LLM_KEY", "proxy-test-key")
    monkeypatch.setenv("LOCAL_STT_URL", "http://stt-box.local:9000/v1/audio/transcriptions")
    h = _handler(lp)
    posts = []

    class _Boom:
        is_closed = False

        async def post(self, url, **kwargs):
            posts.append((url, (kwargs.get("headers") or {}).get("Authorization")))
            raise lp.httpx.ConnectError("down")

    h._http_client = _Boom()

    async def local(*a, **k):
        return "hello"

    monkeypatch.setattr(h, "_transcribe_onboard", local)
    await h._transcribe_audio(h._pcm_to_wav(b"\x00\x40" * 1600))
    proxy = [a for u, a in posts if "litellm.local" in u]
    other = [a for u, a in posts if "stt-box.local" in u]
    assert proxy == ["Bearer proxy-test-key"]
    assert other and all(a != "Bearer proxy-test-key" for a in other)


@pytest.mark.asyncio
async def test_device_first_content_timeout_is_longer(lp, monkeypatch):
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8080/v1")
    ps.set_scope("device")
    assert lp.llm_first_content_s() >= 25.0
    ps.set_scope("lan")
    monkeypatch.delenv("REACHY_DEVICE_LLM_MODEL", raising=False)
    assert lp.llm_first_content_s() == 12.0


@pytest.mark.asyncio
async def test_lan_device_fallback_uses_device_first_content(lp, monkeypatch):
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "lan")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    ps.set_scope("lan")
    h = _handler(lp)
    budgets = []
    real = h._consume_chat_sse

    async def wrap(*a, **k):
        budgets.append(k.get("first_content_s"))
        return await real(*a, **k)

    h._consume_chat_sse = wrap
    seen = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            seen.append(url)
            if "litellm.local" in str(url):
                raise lp.httpx.ConnectError("proxy down")
            return _FakeLLM()

    h._http_client = _Rec()

    async def _keep_fake(_why: str) -> None:
        return None

    h._reset_http_client = _keep_fake

    async def spy(sentence, gen=None, target=None):
        return None

    h._stream_tts_to = spy
    h._stream_tts_sentence = spy
    await h._run_llm_and_tts("hello there friend")
    assert any("8091" in str(u) for u in seen)
    assert budgets
    assert any(b is not None and b >= 25.0 for b in budgets)


@pytest.mark.asyncio
async def test_chat_targets_exception_under_lan_sends_no_cloud_request(lp, monkeypatch, caplog):
    ps.set_scope("lan")
    monkeypatch.setenv("LOCAL_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "groq-gpt-oss-120b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")

    def boom():
        raise RuntimeError("chat_targets exploded")

    monkeypatch.setattr(ps, "chat_targets", boom)
    h = _handler(lp)
    seen = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            seen.append((url, (kwargs.get("json") or {}).get("model")))
            raise AssertionError("lan fail-closed must not POST")

    h._http_client = _Rec()
    spoken = []

    async def spy(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = spy
    h._stream_tts_to = spy
    with caplog.at_level("ERROR"):
        ok = await h._run_llm_and_tts("hello there friend")
    assert ok is False
    assert seen == []
    assert spoken
    blob = " ".join(spoken).lower()
    assert "lan" in blob or "can't" in blob or "cannot" in blob or "unavailable" in blob
    assert "groq-gpt-oss-120b" not in caplog.text or "fail" in caplog.text.lower() or "error" in caplog.text.lower()


@pytest.mark.asyncio
async def test_lan_normal_path_only_bonsai_then_device_qwen(lp, monkeypatch, caplog):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    monkeypatch.setenv("REACHY_DEVICE_LLM_URL", "http://localhost:8091/v1")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "groq-gpt-oss-120b")
    monkeypatch.setenv("LOCAL_LLM_FALLBACK_MODEL", "gemini-3.5-flash-lite")
    h = _handler(lp)
    seen = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            model = (kwargs.get("json") or {}).get("model")
            seen.append((str(url), model))
            if "litellm.local" in str(url):
                raise lp.httpx.ConnectError("proxy down")
            return _FakeLLM()

    h._http_client = _Rec()

    async def _keep_fake(_why: str) -> None:
        return None

    h._reset_http_client = _keep_fake

    async def spy(sentence, gen=None, target=None):
        return None

    h._stream_tts_to = spy
    h._stream_tts_sentence = spy
    with caplog.at_level("INFO"):
        await h._run_llm_and_tts("hello there friend")
    models = [m for _, m in seen]
    assert models == ["bonsai-local", "qwen3-0.6b"]
    assert "groq-gpt-oss-120b" not in models
    assert "gemini-3.5-flash-lite" not in models
    text = caplog.text
    assert "scope=lan" in text
    assert "targets=[" in text
    assert "lan:bonsai-local" in text
    assert "device:qwen3-0.6b" in text
    assert "model=bonsai-local" in text
    assert "model=qwen3-0.6b" in text
    assert "model=groq-gpt-oss-120b" not in text


@pytest.mark.asyncio
async def test_guard_refuses_lan_destination_with_groq_model(lp, monkeypatch, caplog):
    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    monkeypatch.setenv("REACHY_LAN_LLM_MODEL", "bonsai-local")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")

    def planted():
        return [ps.ServiceTarget(
            "chat_llm", "lan",
            "http://litellm.local:8000/v1/chat/completions",
            "groq-gpt-oss-120b",
        )]

    monkeypatch.setattr(ps, "chat_targets", planted)
    h = _handler(lp)
    seen = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            seen.append((url, (kwargs.get("json") or {}).get("model")))
            return _FakeLLM()

    h._http_client = _Rec()
    spoken = []

    async def spy(sentence, gen=None, target=None):
        spoken.append(sentence)

    h._stream_tts_sentence = spy
    h._stream_tts_to = spy
    with caplog.at_level("INFO"):
        ok = await h._run_llm_and_tts("hello there friend")
    assert seen == []
    assert ok is False
    assert "groq-gpt-oss-120b" in caplog.text
    assert "scope=lan" in caplog.text


@pytest.mark.asyncio
async def test_finish_tts_worker_reraises_cancelled(lp):
    h = _handler(lp)
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.sleep(3600)

    task = asyncio.create_task(hang())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await h._finish_tts_worker(asyncio.Queue(), task)


@pytest.mark.asyncio
async def test_guard_refuse_clears_deferred_mode_writes(lp, monkeypatch):
    from reachy_subconscious_expression_app.conscious import conv_mode_tool as mt

    ps.set_scope("lan")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    monkeypatch.setenv("REACHY_DEVICE_LLM_MODEL", "qwen3-0.6b")

    def planted():
        return [ps.ServiceTarget(
            "chat_llm", "lan",
            "http://litellm.local:8000/v1/chat/completions",
            "groq-gpt-oss-120b",
        )]

    monkeypatch.setattr(ps, "chat_targets", planted)
    flags = []
    real = mt.defer_mode_writes

    def spy(on):
        flags.append(bool(on))
        return real(on)

    monkeypatch.setattr(mt, "defer_mode_writes", spy)
    h = _handler(lp)
    h._http_client = type("R", (), {"is_closed": False, "stream": lambda *a, **k: (_ for _ in ()).throw(AssertionError("no POST"))})()

    async def spy_tts(sentence, gen=None, target=None):
        return None

    h._stream_tts_sentence = spy_tts
    h._stream_tts_to = spy_tts
    assert await h._run_llm_and_tts("hello there friend") is False
    assert False in flags


def test_is_last_model_try_empty_is_false(lp):
    assert lp.is_last_model_try([], "groq-gpt-oss-120b") is False
    assert lp.is_last_model_try(["bonsai-local"], "bonsai-local") is True
    assert lp.is_last_model_try(["bonsai-local", "qwen3-0.6b"], "qwen3-0.6b") is True
    assert lp.is_last_model_try(["bonsai-local", "qwen3-0.6b"], "bonsai-local") is False


@pytest.mark.asyncio
async def test_cloud_chat_does_not_send_proxy_key(lp, monkeypatch):
    ps.set_scope("cloud")
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://litellm.local:8000/v1")
    monkeypatch.setenv("LOCAL_LLM_KEY", "proxy-secret-token")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    monkeypatch.setenv("LOCAL_LLM_URL", "https://api.openai.com/v1")
    monkeypatch.setenv("LOCAL_LLM_MODEL", "gpt-4o-mini")
    h = _handler(lp)
    auths = []

    class _Rec:
        is_closed = False

        def stream(self, method, url, **kwargs):
            auths.append((url, (kwargs.get("headers") or {}).get("Authorization")))
            return _FakeLLM()

    h._http_client = _Rec()

    async def spy(sentence, gen=None, target=None):
        return None

    h._stream_tts_to = spy
    h._stream_tts_sentence = spy
    await h._run_llm_and_tts("hello there friend")
    assert auths
    assert all(a == "Bearer sk-openai-test" for _, a in auths)
    assert all("proxy-secret" not in str(a) for _, a in auths)


@pytest.mark.asyncio
async def test_device_scope_tts_does_not_http(lp, monkeypatch):
    ps.set_scope("device")
    h = _handler(lp)
    http = []

    async def boom(*a, **k):
        http.append("http")
        raise AssertionError("device TTS must not HTTP")

    h._stream_tts_to = boom
    onboard = []

    async def local(sentence, gen=None):
        onboard.append(sentence)

    h._stream_tts_onboard = local
    await h._stream_tts_sentence("hello there friend")
    assert http == []
    assert onboard == ["hello there friend"]
