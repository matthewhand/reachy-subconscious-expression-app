import logging
import os
from pathlib import Path
from typing import Any

import httpx
from openai import AsyncOpenAI
from typing_extensions import Literal, TypedDict
from openai.types.realtime import (
    AudioTranscriptionParam,
    RealtimeAudioConfigParam,
    RealtimeAudioConfigInputParam,
    RealtimeAudioConfigOutputParam,
    RealtimeSessionCreateRequestParam,
)
from openai.types.realtime.realtime_audio_input_turn_detection_param import ServerVad

from reachy_mini_conversation_app.config import (
    HF_BACKEND,
    HF_LOCAL_CONNECTION_MODE,
    config,
    get_hf_direct_ws_url,
    parse_hf_realtime_url,
    get_hf_connection_selection,
)
from reachy_mini_conversation_app.prompts import get_session_voice, get_session_instructions
from reachy_mini_conversation_app.base_realtime import (
    BaseRealtimeHandler,
    InputTranscriptChunksByItem,
    to_realtime_tools_config,
)
from reachy_mini_conversation_app.tools.core_tools import get_active_tool_specs


logger = logging.getLogger(__name__)


def _is_hf_bearer(tok: str) -> bool:
    """True if ``tok`` looks like an HF token, not a LiteLLM / OpenAI sk- key."""
    t = (tok or "").strip()
    if not t:
        return False
    if t.startswith("hf_"):
        return True
    # Refuse the LiteLLM OPENAI_API_KEY shape even if it was copied into HF_TOKEN.
    if t.startswith("sk-"):
        logger.error(
            "refusing a sk- token for Hugging Face realtime "
            "(OPENAI_API_KEY is LiteLLM-only)"
        )
        return False
    return True


def resolve_hf_bearer_token() -> str:
    """Return the Hugging Face bearer for realtime.

    Uses ``HF_TOKEN`` only (process env, then config, then the hub cache).
    Env wins so systemd EnvironmentFile ~/.config/reachy/.env beats a
    huggingface-cli oauth token sitting in stock config / hub-cache
    (those oauth tokens 401 on realtime). Never reads ``OPENAI_API_KEY``
    — that key is LiteLLM-only on this robot and must not be sent to
    Hugging Face (401 / invalid_api_key).
    """
    tok = (os.environ.get("HF_TOKEN") or "").strip()
    if _is_hf_bearer(tok):
        try:
            config.HF_TOKEN = tok
        except Exception:
            pass
        return tok
    tok = (getattr(config, "HF_TOKEN", None) or "").strip()
    if _is_hf_bearer(tok):
        return tok
    tok_file = Path.home() / ".cache" / "huggingface" / "token"
    if tok_file.is_file():
        try:
            val = tok_file.read_text().strip()
            if _is_hf_bearer(val):
                try:
                    config.HF_TOKEN = val
                except Exception:
                    pass
                return val
        except Exception:
            pass
    try:
        from huggingface_hub import get_token
        val = get_token()
        if val and _is_hf_bearer(str(val).strip()):
            tok = str(val).strip()
            try:
                config.HF_TOKEN = tok
            except Exception:
                pass
            return tok
    except Exception:
        pass
    return ""


def _build_openai_compatible_client_from_realtime_url(
    realtime_url: str,
    bearer_token: str | None,
) -> tuple[AsyncOpenAI, dict[str, str]]:
    """Build an OpenAI-compatible realtime client from a direct websocket/base URL.

    ``bearer_token`` must be an HF token. An empty token is an error — we
    never fall back to ``OPENAI_API_KEY`` (the SDK would if ``api_key``
    were omitted) and never send a dummy key (HF returns 401 invalid_api_key).
    """
    token = (bearer_token or "").strip()
    if not token or not _is_hf_bearer(token):
        raise RuntimeError(
            "HF_TOKEN is required for Hugging Face realtime. "
            "OPENAI_API_KEY is LiteLLM-only and must not be sent to HF."
        )
    parsed = parse_hf_realtime_url(realtime_url)
    client = AsyncOpenAI(
        api_key=token,
        base_url=parsed.base_url,
        websocket_base_url=parsed.websocket_base_url,
    )
    return client, parsed.connect_query


class HFNativeRateAudioPCM(TypedDict):
    """Hugging Face extension for native-rate PCM audio."""

    type: Literal["audio/pcm"]
    rate: None


def _native_rate_audio_pcm() -> HFNativeRateAudioPCM:
    """Return the Hugging Face native-rate PCM config."""
    return {"type": "audio/pcm", "rate": None}


class HuggingFaceRealtimeHandler(BaseRealtimeHandler):
    """Realtime handler for Hugging Face endpoints."""

    BACKEND_PROVIDER = HF_BACKEND
    SAMPLE_RATE = 16000
    REFRESH_CLIENT_ON_RECONNECT = True
    AUDIO_INPUT_COST_PER_1M = 0.0
    AUDIO_OUTPUT_COST_PER_1M = 0.0
    TEXT_INPUT_COST_PER_1M = 0.0
    TEXT_OUTPUT_COST_PER_1M = 0.0
    IMAGE_INPUT_COST_PER_1M = 0.0

    def _get_session_instructions(self) -> str:
        """Return Hugging Face session instructions."""
        return get_session_instructions()

    def _get_session_voice(self, default: str | None = None) -> str:
        """Return the configured Hugging Face session voice."""
        return get_session_voice(default)

    def _get_active_tool_specs(self) -> list[dict[str, Any]]:
        """Return active tool specs for the current session dependencies."""
        return get_active_tool_specs(self.deps)

    def _get_session_config(self, tool_specs: list[dict[str, Any]]) -> RealtimeSessionCreateRequestParam:
        """Return the Hugging Face OpenAI-compatible session config."""
        names = [s.get("name") for s in tool_specs]
        logger.info("HF session tools advertised: %s", names)
        return RealtimeSessionCreateRequestParam(
            type="realtime",
            instructions=self._get_session_instructions(),
            audio=RealtimeAudioConfigParam(
                input=RealtimeAudioConfigInputParam(
                    # The OpenAI SDK type only includes 24 kHz PCM, but the HF
                    # compatible server uses rate=None for native 16 kHz mode.
                    format=_native_rate_audio_pcm(),  # type: ignore[typeddict-item]
                    transcription=AudioTranscriptionParam(model="gpt-4o-transcribe", language="en"),
                    turn_detection=ServerVad(type="server_vad", interrupt_response=True),
                ),
                output=RealtimeAudioConfigOutputParam(
                    format=_native_rate_audio_pcm(),  # type: ignore[typeddict-item]
                    voice=self.get_current_voice(),
                ),
            ),
            tools=to_realtime_tools_config(tool_specs),
            tool_choice="auto",
        )

    def _record_partial_transcript_delta(
        self,
        input_transcript: InputTranscriptChunksByItem,
        item_id: str,
        delta: str,
    ) -> None:
        """Record a Hugging Face partial transcript snapshot."""
        input_transcript.item_id = item_id
        input_transcript.deltas = [delta]

    async def _build_realtime_client(self) -> AsyncOpenAI:
        """Build the Hugging Face OpenAI-compatible realtime client."""
        bearer_token = resolve_hf_bearer_token()
        if not bearer_token:
            raise RuntimeError(
                "HF_TOKEN is required for Hugging Face realtime. "
                "OPENAI_API_KEY is LiteLLM-only and must not be sent to HF."
            )
        connection_selection = get_hf_connection_selection()
        direct_realtime_url = get_hf_direct_ws_url()
        if connection_selection.mode == HF_LOCAL_CONNECTION_MODE:
            if not direct_realtime_url:
                raise RuntimeError("HF_REALTIME_WS_URL must be set when HF_REALTIME_CONNECTION_MODE=local")
            client, connect_query = _build_openai_compatible_client_from_realtime_url(
                direct_realtime_url,
                bearer_token,
            )
            self._realtime_connect_query = connect_query
            logger.info("Using direct Hugging Face realtime endpoint %s", direct_realtime_url)
            return client

        session_url = connection_selection.session_url
        if not session_url:
            raise RuntimeError("Built-in Hugging Face session proxy URL is unavailable")
        if direct_realtime_url:
            logger.info("HF_REALTIME_CONNECTION_MODE=deployed; ignoring HF_REALTIME_WS_URL.")

        allocator_headers = {"Authorization": f"Bearer {bearer_token}"} if bearer_token else None
        async with httpx.AsyncClient(timeout=10.0) as http_client:
            response = await http_client.post(session_url, headers=allocator_headers)
            response.raise_for_status()
            payload = response.json()

        connect_url = payload.get("connect_url")
        if not isinstance(connect_url, str) or not connect_url:
            raise RuntimeError(f"Session allocator response did not contain a valid connect_url: {payload!r}")

        parsed_connect_url = parse_hf_realtime_url(connect_url)
        if not parsed_connect_url.has_realtime_path:
            raise ValueError(f"Expected realtime connect URL ending with /realtime, got: {connect_url}")

        logger.info("Allocated realtime session %s", payload.get("session_id") or "<unknown>")
        client, connect_query = _build_openai_compatible_client_from_realtime_url(
            connect_url,
            bearer_token,
        )
        self._realtime_connect_query = connect_query
        return client
