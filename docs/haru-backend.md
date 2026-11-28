# Haru-4B voice backend (issue #273)

`voice_mode=haru` sends Reachy's microphone audio to a speech.cpp
`/v1/dialogue` WebSocket running Haru-4B and plays Haru's audio as it arrives.
Haru listens and speaks at the same time; there is no separate STT, LLM or TTS.

## Configure

| Env (`~/.config/reachy/.env`) | Meaning |
|---|---|
| `REACHY_HARU_ENABLED=1` | allow the path |
| `REACHY_HARU_URL=wss://<host>/v1/dialogue` | the LAN endpoint (ws:// or wss://) |
| `REACHY_HARU_CA_FILE=<path>` | pinned public certificate for a private TLS edge |
| `REACHY_HARU_ECHO_GATE=1` | send silence while Reachy speaks (default on) |

Pick **Haru-4B speech-to-speech** under Settings > Audio & voice > Voice backend,
or say "use Haru" (`set_voice_mode`). A per-wake-word map
(`REACHY_WAKEWORD_VOICE_MODES=okay_nabu:haru`) wins for that wake word.
`processing_scope=device` blocks it (it is a LAN service).

## What Haru takes (speech.cpp docs, pinned commit cc16a71)

* `docs/server.md` "Conversations": start message = `sample_rate` plus the
  model's request options by name: `voice`, `language`, `seed`, `speak_first`
  and Haru's character card (`name`, `persona`, ...). Server events `started`,
  binary frames, `text`, `end`, `error`; a second conversation gets HTTP 409
  `conversation_in_progress`.
* `docs/models/haru.md` "The character card": `name`, `persona`, `gender`,
  `backchannel` (low/mid/high), `other_name`, `relationship`, `situation`;
  a card needs `language` set (not `auto`).
* `docs/models/haru.md` "Options": `temperature` 0.7, `top_k` 25, `top_p` 1,
  `guidance_scale` 1.5 (1..2), `eop_bias` 0 (above 0 starts speaking sooner),
  `speak_first` false, `max_seconds` 3600.
* Every option is flagged `"steers": true` in `GET /v1/models`
  (`docs/c-api.md`: an option "steers" when it changes what the model does).
  There is no option named "steering" and no system prompt; the card is the prompt.
* `docs/models/haru.md` intro: a pretrained base model that "does not follow
  instructions as an assistant does". No tool calling.

Reachy's defaults (`conversation/haru_config.py`): `language=en`,
name and persona = the active Reachy persona's name and attitude (capped at
400 chars; "Reachy" if none),
`backchannel=low` (speaker next to mic), relationship/situation describing a
home robot, official sampling defaults.

## Measure without a microphone

    python -m reachy_subconscious_expression_app.conversation.haru_replay \
        fixture.pcm out-dir --trailing-silence 6 [--card]

Writes `trace.json` (timestamped events, per-frame times, first audible output,
frame-response p50/p95, overlapping input/output frames) and `reply.wav`.

## Disable

Set `REACHY_HARU_ENABLED=0` (or remove the `REACHY_HARU_*` lines) and pick
another backend; `voice_mode=haru` then fails closed and logs why.
