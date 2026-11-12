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
  "hey_mycroft": {"conversation": "openai", "realtime_model": "gpt-realtime-mini"}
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
REACHY_F5_TTS_URL=http://<f5-tts-host>:9091  # optional; unset = skip F5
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
- OpenAI wake without `REACHY_OPENAI_REALTIME_KEY`, or refused by the cost
  guard (below): WARN, the robot-wide backend answers.
- Persona selection from the WebUI follows the same map (it is persona-keyed).

## OpenAI Realtime cost guard (#71)

OpenAI Realtime is billed per audio token. Every `conversation: openai`
session goes through `conversation/realtime_guard.py` (policy) and
`conversation/guarded_realtime.py` (enforcement):

| Guard | Value |
|---|---|
| Master switch | `REACHY_RT_ENABLED` (default **off**) |
| Explicit start | one-shot arm, expires in 2 min. From a local chat, say **"start the OpenAI test"** (or "start the OpenAI voice test" / "arm the OpenAI voice test" / "begin the OpenAI realtime test" / "start the realtime test") — that hands off straight into one session, no sleep and no second wake word. The `/workspace` **Arm 60 s test** button (`POST /realtime/arm`) still waits for **hey mycroft**; that model is ignored unless the arm is live, and uses normal sensitivity while it is. |
| Model | `gpt-realtime-mini` only; anything else is forced to mini |
| Per session | 60 s hard (asyncio watchdog), plus a backstop thread at 65 s |
| Idle | closes after 15 s with no speech or audio either way |
| Per day | 120 s and $0.20 (estimated at mini prices), in `realtime-budget.json`; time is reserved up front |
| Reconnect | none; one websocket per session |
| Refused while | sleep-locked, e-stopped, another session is running, or no key |
| Closes on | sleep-lock, e-stop, conversation stop; afterwards the robot is asked to sleep |
| Key | only `REACHY_OPENAI_REALTIME_KEY`, explicit api.openai.com base URL; the process env `OPENAI_API_KEY` / `OPENAI_BASE_URL` are never changed |
| Output | `max_output_tokens` 1024 |

Env can only lower the caps: `REACHY_RT_MAX_S`, `REACHY_RT_DAILY_S`,
`REACHY_RT_DAILY_USD`, `REACHY_RT_IDLE_S`, `REACHY_RT_MAX_OUTPUT_TOKENS`.
`GET /realtime/status` shows usage and remaining budget, never the key.

## Not done

- No WebUI editor for the map (edit the JSON).
- OpenAI Realtime is tested against a fake websocket and a fake clock only;
  no live session has been run against api.openai.com.
