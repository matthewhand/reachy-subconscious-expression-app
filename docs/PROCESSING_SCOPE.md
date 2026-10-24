# Processing scope (device / LAN / cloud)

One setting, `processing_scope`, chooses where Reachy may run speech and
chat. Default is **`cloud`** — today's behaviour, so deploy does not change.

| Value | Meaning |
|---|---|
| `device` | This robot only. No outbound calls for audio, text or LLM. Stages without an on-device option degrade (chat says once that it cannot chat offline). |
| `lan` | On-device plus home-LAN services (moss, sanotts, NeMo diarize, LiteLLM **only** for models that are not known cloud aliases). Hugging Face expression LLM is skipped (it is cloud). |
| `cloud` | Current mix. Default. |

Persisted in `user-settings.json` (`REACHY_USER_SETTINGS_FILE`). Live: the
resolver re-reads the file, so Settings and the voice tool apply on the next
turn without a process restart. Switching the conversation *backend class*
(Hugging Face Realtime vs local pipeline) still takes effect at the next
hang-up / new chat.

No hosts or keys live in this setting. The web UI must not open LAN sockets
itself.

## How to set it

- Settings → Audio & voice → Processing scope (On-device / LAN / Cloud radios)
- Voice: `set_processing_scope` (`device` / `lan` / `cloud`) — no phrase list
- `/config/processing_scope` PUT `{ "scope": "lan" }`
- `/state` and the header chip show the active value

## LiteLLM / LAN chat

LAN mode keeps `LOCAL_LLM_MODEL` only when the id does not look like a cloud
alias (`gemini`, `gpt-`, `claude`, …). If the primary is a cloud alias and
there is no on-device chat LLM (gap), chat is unavailable and Reachy says so
once. We cannot prove a LiteLLM route stays on the LAN beyond the model-id
heuristic — documented, not speculative.

## Audit (2026-10-24)

| Stage | Today | Where | On-device alternative | Gap? |
|---|---|---|---|---|
| Wake word | `WakeWordListener` TFLite / OpenWakeWord | on-device `wakewords/listener.py:79` | already on-device | — |
| VAD | webrtcvad / RMS, 16 kHz 20 ms | on-device `conversation/local_pipeline.py` (`_detect_speech`) | already on-device | — |
| STT | `LOCAL_STT_MODE=auto`: LAN moss / whisper HTTP first | LAN `local_pipeline.py` `_transcribe_remote`; mode `onboard_stt.py:59` | faster-whisper `tiny.en` (`onboard_stt.py`) | device scope forces onboard |
| Diarization | moss `[Sxx]` tags on the LAN STT clip | LAN `remote_stt.py` | none on-device | live NeMo WS (`live_diarize.diarize_enabled()`: env flag AND scope; off in device). No on-device diarize |
| Chat LLM | `LOCAL_LLM_URL` LiteLLM (`local_pipeline.py` `_run_llm_and_tts`) | LAN or cloud via the gateway | none in tree | **gap**: no on-device chat LLM |
| LLM fallback | `LOCAL_LLM_FALLBACK_MODEL` (e.g. gemini) on the same URL | often cloud | none | LAN mode drops cloud model ids |
| Expression LLM | Hugging Face Inference | cloud `subconscious/expression_llm.py:68` (`hf_llm`) | none | **gap** for device/lan |
| TTS (chat) | audio.cpp-hub / F5 HTTP (`tts/speech_target.py:130`) | LAN (typical) | piper / espeak / supertonic `tts/engines.py` | device skips HTTP targets |
| Wake acks | network TTS if configured, else piper | LAN then on-device `guardian/orchestrator.py` greet + `tts/wake_cache.py:44` | piper | device/lan-without-LAN-TTS → piper |
| Vision / pose | Haar then YOLO `guard/vision.py:294`, pose `guard/pose.py:3` | on-device | already on-device | — |
| MCP / HA | enabled bridges spawned into chat | LAN or cloud `conscious/conv_mcp_tools.py:415` | none | **gap**: device skips all MCP. LAN does not inspect each bridge URL (roadmap) |

Verified paths only. Do not invent an on-device LLM or a cloud STT in this
change.

Announcements (boot / wake greetings, desire announces) use the same
`NetworkTTSEngine.is_available()` gate, so device scope never calls network
TTS and LAN scope needs a LAN TTS URL. Piper reads only its cached voice
(`local_files_only`) outside cloud scope. Not covered by this setting:
guard-mode vision LLM, Slack, Home Assistant and notification LLM calls
(they are not speech or chat).

## Live vs restart

| Surface | Live? |
|---|---|
| STT / chat LLM / TTS HTTP / expression HF / MCP install / wake-ack engine | yes, next call |
| Hugging Face / Gemini / OpenAI *realtime backend class* | next conversation |
| Process-wide HTTP clients already open | next request; they are not reused when the scope forbids the call |

## Tests

```
python3 -m pytest tests/unit/core/test_processing_scope.py \
  tests/unit/conversation/test_processing_scope_pipeline.py \
  tests/unit/conscious/test_processing_scope_tool.py \
  tests/webui/test_processing_scope_settings.py -q
```
