# Wake-word voice pipelines

Each wake-word summons a persona (persona id == wake-word id). A *pipeline*
says how that persona talks. Three streams:

| Stream | `conversation` | `tts` | Where it runs |
|---|---|---|---|
| audio.cpp-hub (default) | `local` | `audiocpp` | Whisper + LiteLLM + hub `/v1/audio/speech` (Breeze, ...) |
| F5-TTS | `local` | `f5` | same STT/LLM, voice from `openai-f5-tts` `/v1/audio/speech/stream` |
| OpenAI Realtime | `openai` | n/a | speech-to-speech on api.openai.com |

## Config

`~/.local/state/reachy/wake-pipelines.json` (override: `REACHY_WAKE_PIPELINE_FILE`).
Hand-editable; read on every sentence / session, so no restart. Bad values are
dropped with a WARN, never fatal. Absent field = inherit the robot-wide setup.

```json
{
  "okay_nabu":   {"conversation": "local", "tts": "audiocpp", "tts_model": "breeze"},
  "alexa":       {"conversation": "local", "tts": "f5", "tts_voice": "Emilia"},
  "hey_mycroft": {"conversation": "openai", "realtime_model": "gpt-realtime-2"}
}
```

| Field | Meaning |
|---|---|
| `conversation` | `local` or `openai` |
| `tts` | `audiocpp` or `f5` (local conversation only) |
| `tts_model` | hub model name (`tts: audiocpp`) |
| `tts_voice` | F5 voice = checkpoint folder name on the F5 server (`tts: f5`) |
| `realtime_model` | OpenAI realtime model id (`conversation: openai`) |

The wake-word still has to be armed (`wake-armed.json`) and routed to chat
(`wake-modes.json`: `expressive_chat`; `idle` words never open a conversation).
Action words (`okay_computer` = help; the guard word when
`REACHY_GUARD_WAKE_MODEL` is set) dispatch before any of this.

## Environment (`~/.config/reachy/.env`)

```
REACHY_F5_TTS_URL=http://10.0.0.133:9091     # default
REACHY_F5_TTS_KEY=...                        # the F5 container's API_KEY
REACHY_F5_TTS_VOICE=Emilia                   # default voice when tts_voice unset
REACHY_F5_TTS_SPEED=1.0                      # optional
REACHY_OPENAI_REALTIME_KEY=sk-...            # real OpenAI key (stream 3 only)
```

`REACHY_OPENAI_REALTIME_KEY` is deliberately not `OPENAI_API_KEY`: on this robot
that name is the LAN LiteLLM proxy key and must never reach api.openai.com.

## Behaviour

- F5 failure before any audio was queued falls back to the hub for that
  sentence and parks F5 for 60 s (one timeout, not one per sentence).
- F5's first request for a voice can take 20-40 s (checkpoint load); the
  first-byte budget is 75 s. Warm first-audio is ~3-4 s per sentence.
- F5 audio is 16 kHz int16; the rate comes from `X-Sample-Rate`.
- OpenAI wake without `REACHY_OPENAI_REALTIME_KEY`: WARN, the robot-wide
  backend answers. The env switch is session-scoped and restored on exit.
- Persona selection from the WebUI follows the same map (it is persona-keyed).

## Not done

- No WebUI editor for the map (edit the JSON).
- OpenAI Realtime path is unit-tested at the env/session boundary only; it has
  not been exercised against api.openai.com.
