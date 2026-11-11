# Live NeMo diarize (optional)

Env-gated sidecar so Reachy can notice when more than one person is talking.
Verified for **2- and 3-speaker** audio only — do not claim more.

Unset `REACHY_DIARIZE_DISCOVERY_URL` leaves the feature **off**. Moss STT,
turn timing, and mic behaviour are unchanged. Every stage asks
`live_diarize.diarize_enabled()`: the env flag AND `processing_scope`
(off in `device`; `lan` needs a LAN discovery URL). Do not scatter extra
ifs. A scope switch mid-chat stops the audio tee at once; the idle socket
closes at the end of that conversation.

This sidecar is optional labelling while `voice_mode=local`. The distinct
`diarize` voice mode (`docs/pipecat-integration.md`) uses a pluggable
diarizer (MOSS batch or this NeMo stream) and **fails visible** if that
backend is down — it does not fall back to ordinary STT.

## Enable

On the robot, set the discovery POST URL (no host in git):

```
REACHY_DIARIZE_DISCOVERY_URL=http://<diarize-host>:7861/connect
```

Then restart the guardian. The app `POST`s that URL (empty body) and expects
`{"ws_url":"ws://<host>:8766"}`. It opens **one** WebSocket, sends an RTVI
`client-ready` frame, then tees the existing 16 kHz mono s16le / 20 ms mic
chunks as Pipecat `OutputAudioRawFrame` protobufs.

The web UI must not connect. The conversation pipeline owns the only client.

## Integration (lowest-latency path)

Moss (or Whisper) STT still owns the turn text and when the LLM starts.
NeMo is a parallel sidecar: we never wait for it.

At turn commit, the latest **final** NeMo utterance supplies a session
label. The moss wording is kept and prefixed, e.g. `Speaker 1: …`.
NeMo wording is not substituted. Interim revisions overwrite one slot and
are never appended as turns.

Per-turn logs:

* `Local pipeline diarize: used=… speaker=… age_ms=… moss_chars=…`
* the existing `Local pipeline turn` line adds `diarize_speaker=` and
  `diarize_age_ms=`

A final older than 5 s is ignored so a late label cannot mark the next
speaker.

## Prompt

The system prompt already explains moss `[S01]`/`[S02]` tags. It now also
says `Speaker N:` / `<speaker_N>` are temporary session labels, may
renumber after a reset, are not identities, and must never be spoken.
The model should notice more than one person and address the right one.
There is no keyword matching for modes.

TTS sanitizes `[Sxx]`, bare `S01`, `<speaker_N>`, and `Speaker N:`.

## Privacy

Mic audio is streamed only during an active conversation (after a wake or
wave into chat). Never while SLEEPING, in Statue rest, or idle. The room
mic is never written to disk. The socket closes on sleep and at
conversation end (`close_from_guardian` / pipeline `shutdown`).

## Robustness

Failed discovery, an unavailable service, a disconnect, or shutdown must
not block or crash the pipeline. The moss path continues. Reconnect uses
exponential backoff (0.5 s → 30 s). State changes log once
(`connecting`, `connected`, `discovery_failed`, `disconnected`,
`disabled`, `closed`).

## Dependencies

Default robot extras are unchanged. `websockets` is already a project
dependency.

**Do not install `pipecat-ai` on the Pi 5.** Version 1.13.0 is a
12,056,923-byte wheel and pulls onnxruntime, numba, openai, pillow,
resampy, soundfile, and soxr. The app ships a `frames.proto`-compatible
codec in `conversation/pipecat_codec.py` (no extra package).

A workstation that wants the official serializer can install
`pipecat-ai` separately; it is not required and is not an extra on this
package.

## Service contract

Streaming Pipecat WebSocket protocol — not REST. Do not POST JSON, WAV,
or base64 audio after discovery. Use the direct LAN HTTP discovery URL
plus the returned `ws_url`, not the HTTPS browser UI. Do not send
credentials or unrelated data.

Speaker identity is a text prefix `<speaker_N>`, not a separate field.
Treat the numbers as temporary diarization labels.
