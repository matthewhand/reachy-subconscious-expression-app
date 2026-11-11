"""Pluggable diarizer: moss batch vs nemo stream; never silent STT swap."""

from __future__ import annotations

import io
import wave

import httpx
import pytest

from reachy_subconscious_expression_app.conversation import diarizer as dz
from reachy_subconscious_expression_app.conversation import moss_diarize as md
from reachy_subconscious_expression_app.conversation import voice_mode as vm
from reachy_subconscious_expression_app.core import processing_scope as ps
from reachy_subconscious_expression_app.core import user_settings as us


def _wav(duration_s: float = 0.2) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * int(16000 * duration_s))
    return buf.getvalue()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.delenv(vm.DIARIZER_ENV, raising=False)
    monkeypatch.delenv("REACHY_DIARIZE_DISCOVERY_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_BASE_URL", raising=False)
    monkeypatch.delenv("REACHY_LAN_STT_MODEL", raising=False)
    monkeypatch.delenv("LOCAL_STT_URL", raising=False)
    monkeypatch.delenv("LOCAL_LLM_KEY", raising=False)
    us._cache["key"] = None
    us._cache["data"] = {}
    dz.reset_for_tests()
    yield
    dz.reset_for_tests()
    us._cache["key"] = None
    us._cache["data"] = {}


def test_get_diarizer_defaults_to_moss():
    backend = dz.get_diarizer()
    assert backend.name == "moss"


def test_get_diarizer_nemo_when_configured(monkeypatch):
    monkeypatch.setenv(vm.DIARIZER_ENV, "nemo")
    assert dz.get_diarizer().name == "nemo"


def test_moss_unavailable_without_stt_target():
    ps.set_scope("lan")
    assert dz.get_diarizer().available() is False


def test_moss_available_via_lan_proxy(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "whisper-1")
    ps.set_scope("lan")
    backend = dz.get_diarizer()
    assert backend.name == "moss"
    assert backend.available() is True


def test_moss_available_when_llm_allow_list_is_chat_only(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "bonsai-local")
    ps.set_scope("lan")
    assert dz.get_diarizer().available() is True


def test_moss_unavailable_in_device_scope(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-diarize")
    monkeypatch.setenv("REACHY_LAN_LLM_MODELS", "moss-diarize")
    ps.set_scope("device")
    assert dz.get_diarizer().available() is False


@pytest.mark.asyncio
async def test_moss_posts_model_and_parses_text(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "whisper-1")
    ps.set_scope("lan")
    seen: list[tuple[str, str]] = []

    class _Resp:
        status_code = 200

        def json(self):
            return {
                "text": "[0.06][S01] Hello ...[4.02][4.91][S02] And I am ...[8.88]",
                "segments": None,
                "words": None,
            }

    async def fake_post(url, **kwargs):
        seen.append((url, (kwargs.get("data") or {}).get("model")))
        return _Resp()

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        post = staticmethod(fake_post)

    monkeypatch.setattr(md.httpx, "AsyncClient", _Client)
    result = await dz.get_diarizer().diarize_wav(_wav())
    assert seen
    assert seen[0][1] == "moss-diarize"
    assert "/audio/transcriptions" in seen[0][0]
    assert result.backend == "moss"
    assert result.segments[0].speaker_id == 1
    assert "Speaker 1:" in result.text_for_llm
    assert "[S01]" not in result.text_for_llm


@pytest.mark.asyncio
async def test_moss_unlabeled_text_is_unavailable_not_plain_stt(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "whisper-1")
    ps.set_scope("lan")

    class _Resp:
        status_code = 200

        def json(self):
            return {"text": "just words with no speaker labels",
                    "segments": None, "words": None}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(md.httpx, "AsyncClient", _Client)
    with pytest.raises(dz.DiarizerUnavailable) as exc:
        await dz.get_diarizer().diarize_wav(_wav())
    assert exc.value.say == vm.DIARIZE_UNAVAILABLE_LINE


@pytest.mark.asyncio
async def test_moss_http_failure_is_unavailable_not_plain_stt(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    monkeypatch.setenv("REACHY_LAN_STT_MODEL", "moss-diarize")
    ps.set_scope("lan")

    async def boom(*a, **k):
        raise httpx.ConnectError("down")

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        post = staticmethod(boom)

    monkeypatch.setattr(md.httpx, "AsyncClient", _Client)
    with pytest.raises(dz.DiarizerUnavailable) as exc:
        await dz.get_diarizer().diarize_wav(_wav())
    assert exc.value.say == vm.DIARIZE_UNAVAILABLE_LINE


@pytest.mark.asyncio
async def test_moss_non_json_is_unavailable_not_plain_stt(monkeypatch):
    monkeypatch.setenv("REACHY_LAN_BASE_URL", "http://proxy.lan:8000/v1")
    ps.set_scope("lan")

    class _Resp:
        status_code = 200

        def json(self):
            raise ValueError("not json")

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return _Resp()

    monkeypatch.setattr(md.httpx, "AsyncClient", _Client)
    with pytest.raises(dz.DiarizerUnavailable) as exc:
        await dz.get_diarizer().diarize_wav(_wav())
    assert "non-JSON" in str(exc.value)
    assert exc.value.say == vm.DIARIZE_UNAVAILABLE_LINE


def test_nemo_unavailable_when_discovery_unset():
    from reachy_subconscious_expression_app.conversation.diarizer import NemoStreamingDiarizer

    backend = NemoStreamingDiarizer()
    assert backend.available() is False


def test_never_returns_whisper_as_a_diarizer(monkeypatch):
    monkeypatch.setenv(vm.DIARIZER_ENV, "whisper")
    assert dz.get_diarizer().name == "moss"


@pytest.mark.asyncio
async def test_nemo_uses_live_final_not_batch_wav(monkeypatch):
    from reachy_subconscious_expression_app.conversation import live_diarize as ld
    from reachy_subconscious_expression_app.conversation.diarizer import NemoStreamingDiarizer

    monkeypatch.setenv("REACHY_DIARIZE_DISCOVERY_URL", "http://diarize.lan:7861/connect")
    ps.set_scope("lan")
    client = ld.LiveDiarizeClient(discovery="http://diarize.lan:7861/connect")
    client.allow()
    client._ready = True
    client.handle_rtvi({
        "label": "rtvi-ai",
        "type": "user-transcription",
        "data": {"text": "<speaker_1> Hello there", "final": True},
    })
    monkeypatch.setattr(ld, "get_client", lambda: client)
    result = await NemoStreamingDiarizer().diarize_wav(_wav())
    assert result.backend == "nemo"
    assert result.text_for_llm.startswith("Speaker 1:")
    assert "Hello there" in result.text_for_llm


@pytest.mark.asyncio
async def test_nemo_ready_without_label_is_unavailable(monkeypatch):
    from reachy_subconscious_expression_app.conversation import live_diarize as ld
    from reachy_subconscious_expression_app.conversation.diarizer import NemoStreamingDiarizer

    monkeypatch.setenv("REACHY_DIARIZE_DISCOVERY_URL", "http://diarize.lan:7861/connect")
    ps.set_scope("lan")
    client = ld.LiveDiarizeClient(discovery="http://diarize.lan:7861/connect")
    client.allow()
    client._ready = True
    monkeypatch.setattr(ld, "get_client", lambda: client)
    with pytest.raises(dz.DiarizerUnavailable) as exc:
        await NemoStreamingDiarizer().diarize_wav(_wav())
    assert "no live speaker label" in str(exc.value)
    assert exc.value.say == vm.DIARIZE_UNAVAILABLE_LINE
