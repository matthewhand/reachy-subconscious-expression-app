# Pipecat voice modes (phase 1)

Two **distinct** voice paths sit behind a user setting and an LLM tool.
Default robot behaviour is unchanged: `voice_mode` defaults to `local`,
the Pipecat adapter is **off** unless env enables it, and the existing
wake-word → local pipeline path is not moved.

No private IPs, LAN hostnames, device home paths, or secrets. Endpoints
come only from env (placeholders in `.env.example`). The shared Pipecat
server is not modified.

## Existing flow map

### 1. Wake-word → chat

| Step | Where |
|---|---|
| Mic capture at 16 kHz int16 | `wakewords/listener.py` (`WakeWordListener`, `SAMPLE_RATE_HZ`, `BLOCK_SIZE`) |
| Feature extract + detectors | `WakeWordListener` fans to every armed model (`wakewords/registry.py`, `wakewords/armed_set.py`) |
| Sensitivity / cooldown | `wakewords/sensitivity.py`, `wakewords/gating.py` |
| Guardian callback | `guardian/orchestrator.py` `Guardian._on_wake_event` |
| Route (help / guard / idle / ha_assist / chat) | `guardian/wake_router.py` `WakeRouter.route` + `wakewords/mode_map.py` |
| Persona 1:1 with wake id | `identity/personas.py` `persona_for_wake` → `Guardian._activate_persona_for_wake` |
| Greet + start conv | `_enqueue_greet_desire`, `_start_conversation` → `conscious.start()` |
| Which STT/LLM/TTS stack | `wakewords/pipeline_map.py` (`local` vs `openai` realtime) + `conversation/backend_selector.py` `get_realtime_handler` |

Action words never switch persona and never start a conversation.
`processing_scope.prefer_local_pipeline()` forces `LocalPipelineHandler`
when the scope is `device` or `lan`. There is **no** transcript keyword
matching for modes (`processing_scope.DEVICE_SLEEP_STOP_FAST_PATH` is
false on purpose).

### 2. Audio input, VAD, barge-in

| Step | Where |
|---|---|
| Conv mic frames | `conversation/local_pipeline.py` `LocalPipelineHandler.receive` |
| Downmix / resample to 16 kHz mono s16le | `_to_pcm16_mono` + interpolate in `receive` |
| 20 ms / 640-byte frames | `_frame_bytes`, `_frame_duration_s` |
| VAD | `_detect_speech` — `webrtcvad` mode 2, RMS fallback |
| Barge-in / STT gate | `conversation/barge_policy.py` (`docs/BARGE_IN.md`) |
| Expression-model storm flag | `core/barge_signal.py` |

The wake-word listener releases the mic when a conversation starts
(`listening.suspend_for_conversation`). Room mic is never written to disk.

### 3. STT → LLM → sentence-streaming TTS + think cue

`LocalPipelineHandler` (`conversation/local_pipeline.py`):

1. `_process_turn` → `_transcribe_audio` — remote primary
   (`conversation/remote_stt.py`) via `processing_scope.stt_targets()`,
   then Whisper fallback, then onboard tiny.en only in `device` scope.
2. `_respond_to_transcript` → `_run_llm_and_tts`.
3. Chat targets from `processing_scope.chat_targets()` — **fail-closed**
   in `lan` / `device` so a cloud alias never leaks (#174).
4. `SentenceChunker` starts TTS per closed sentence
   (`_stream_tts_sentence` / `_stream_tts_to`).
5. Think cue (`expression/think_cue.py`) on an accepted transcript;
   cancelled on first reply audio, barge-in, error, or cancel.

### 4. Persona handling

| Piece | Where |
|---|---|
| Registry (id == wake-word id) | `identity/personas.py` `Persona`, `WAKE_TO_PERSONA` |
| Live pick | `current_persona` / `set_current_persona` |
| Wake switches persona first | `Guardian._activate_persona_for_wake` |
| Greeting uses that voice | `_enqueue_greet_desire` |
| Pipeline map is persona-keyed | `wakewords/pipeline_map.py` |

Personas are characters + voices. They are **not** the two voice modes
below. `body` / `request_data` on the Pipecat session still carry
`voice_mode` + persona id (harmless). The live runner ignores them
today; we do not invent modes from wording.

### 5. Diarization dependencies (two backends)

#### A. MOSS batch (available today)

OpenAI-style `POST …/v1/audio/transcriptions` multipart
(`model=moss-diarize`, `file=wav`). Whole utterance, not streaming.
LAN scope uses the LiteLLM proxy (`processing_scope.stt_targets()`),
never a new host env. Direct hub URL is allowed only when it classifies
as lan/device. `REACHY_LAN_LLM_MODELS` is a chat-model allow-list and
does **not** gate `moss-diarize`.

Labels live **only** in `text` (`segments` / `words` are null):

```
[0.06][S01] Hello ...[4.02][4.91][S02] And I am ...[8.88]
```

Parser: `conversation/moss_diarize.py` `parse_moss_diarize_text`.
Existing `remote_stt.strip_moss_tags` / `speaker_count` still strip or
count `[Sxx]` for TTS / barge / filter; they do not replace this parser.

~0.6–1.0 s for a ~9 s clip.

#### B. NeMo streaming (optional; currently down)

Documented in `docs/LIVE_DIARIZE.md`. Code: `conversation/live_diarize.py`.

| Contract | Detail |
|---|---|
| Gate | Unset `REACHY_DIARIZE_DISCOVERY_URL` = **off**. Also `diarize_enabled()` ∧ `allows_url("diarize", url)`. |
| Discovery | `POST` empty body → `{"ws_url":"ws://…"}` |
| Wire | One WebSocket; RTVI `client-ready`; 16 kHz mono s16le / 20 ms Pipecat protobuf frames |
| Codec | `conversation/pipecat_codec.py` (no `pipecat-ai` on the Pi 5) |
| Labels | `<speaker_N>` prefix; moss STT still owns wording **in the optional sidecar** |
| Cardinality | One app-side client; web UI must not connect |

The sidecar, when `voice_mode=local` and the env is set, still must not
block moss. That is **not** the `diarize` voice mode.

## Two distinct voice modes

Selection is **only** the `voice_mode` user setting plus the
`set_voice_mode` LLM tool (enum in the schema). No phrase lists.

| Value | Meaning | When the dependency is down |
|---|---|---|
| `local` (default) | Today's wake-word → `LocalPipelineHandler`. Optional NeMo sidecar unchanged if its env is set. | n/a |
| `pipecat_fast` | After a wake that opens chat, SmallWebRTC to the Pipecat runner (fast AI path). Opus 48 kHz. Session `body` / `request_data` still carry mode + persona (harmless; the live runner ignores them). The client **awaits ready** (`REACHY_PIPECAT_READY_TIMEOUT_S`, default 5 s) before deciding. | **No fallback by default.** `REACHY_PIPECAT_FALLBACK=none` (unset = none): ERROR log, `voice_path=pipecat_unavailable` on `/routing` and `/state`, do **not** run local STT/LLM/TTS, no spoken line. `REACHY_PIPECAT_FALLBACK=local` (opt-in): speak `PIPECAT_FALLBACK_LINE` once and use local — only on a user-initiated conversation, never while asleep / sleep-locked / e-stopped / quiet hours. **Cloud egress under lan/device** unless `REACHY_PIPECAT_LAN_ONLY=1`. Never use a diarizer as a stand-in. |
| `diarize` | Speaker-aware session. Uses the **configured** diarizer (`REACHY_DIARIZER`: `moss` now, `nemo` when that sidecar is up). | **Fail visible.** Spoken + logged. Do **not** run ordinary STT (no whisper / tiny.en swap). Do **not** open Pipecat as a substitute. |

Master switches (all default off / unset):

```
REACHY_PIPECAT_ENABLED=0
REACHY_PIPECAT_URL=http://<pipecat-host>:8186
REACHY_PIPECAT_TRANSPORT=smallwebrtc
REACHY_PIPECAT_LAN_ONLY=0
REACHY_PIPECAT_FALLBACK=none
REACHY_PIPECAT_READY_TIMEOUT_S=5
REACHY_PIPECAT_RECONNECT=2
REACHY_PIPECAT_RECONNECT_BACKOFF_S=0.4
REACHY_DIARIZER=moss
REACHY_DIARIZE_MOSS_MODEL=moss-diarize
REACHY_DIARIZE_DISCOVERY_URL=http://<diarize-host>:7861/connect
```

Processing scope (#174): Pipecat and diarize URLs go through
`allows_url`. `device` never opens a LAN/cloud URL. `lan` refuses a URL
that classifies as cloud. The live Pipecat runner's LLM can be a
**cloud** model behind a LAN hop, so the `pipecat` stage is treated as
cloud egress unless `REACHY_PIPECAT_LAN_ONLY=1` (only set after
verifying the server uses LAN-only models). Stages: `pipecat`, `diarize`.

### How to select

- Voice: `set_voice_mode` with `mode` ∈ `local` | `pipecat_fast` | `diarize`.
  The model must pick the enum, not parse keywords.
- Persist: `user_settings.voice_mode` (allow-listed; no URLs or keys).
- Read-back: `report_settings` includes the live value. `/state` and
  `/routing` (conversation row) expose `voice_path` from the live
  contract `/tmp/reachy-voice-path.json` (`REACHY_VOICE_PATH_FILE`):
  `pipecat` / `pipecat_unavailable` / `local` plus `reason`, `updated_at`,
  and the writer `pid`. The WebUI is a separate process and must not
  derive the live path from config. The pipeline rewrites the file about
  every 20 s while a session is live. A live writer pid keeps the
  snapshot even past `REACHY_VOICE_PATH_STALE_S` (default 60 s), so a
  conversation longer than 60 s stays `pipecat` / `local`. Missing,
  corrupt, or dead-pid files do **not** show a bare `unknown`: they
  show the configured path labelled as configured (`pipecat (configured)`,
  `diarize (configured)`, or `local (configured)`). Live
  `pipecat_unavailable` still surfaces as itself (warn on `/routing`).
- Which diarizer: env `REACHY_DIARIZER` (`moss` \| `nemo`). Not a keyword.
- Web UI editor is **not** in this phase.

A wake-word still picks the **persona**. `voice_mode` picks the **path**.

`REACHY_WAKEWORD_VOICE_MODES` (e.g. `okay_nabu:pipecat_fast`) maps a wake
id onto a mode. **At each new conversation** the pipeline clears the
`set_voice_mode` session override, so the wake-word map wins for that
turn. `set_voice_mode` still overrides for the rest of the current
session until the next conversation starts.

### Fallbacks (do not mix the modes)

```
voice_mode=local
    → LocalPipelineHandler. Optional live_diarize sidecar if env set.

voice_mode=pipecat_fast
    → await SmallWebRTC ready (REACHY_PIPECAT_READY_TIMEOUT_S, default 5s).
      if adapter enabled ∧ URL allowed ∧ (cloud scope
          ∨ REACHY_PIPECAT_LAN_ONLY ∨ REACHY_PIPECAT_ALLOW_CLOUD)
          ∧ session becomes ready:
          Pipecat SmallWebRTC client (voice_path=pipecat)
      else if REACHY_PIPECAT_FALLBACK=local:
          speak PIPECAT_FALLBACK_LINE once (only when playback is allowed),
          log, use local. Never speak while SLEEPING / sleep-locked /
          e-stopped / quiet hours.
      else (default REACHY_PIPECAT_FALLBACK=none, including unset):
          ERROR log with reason, voice_path=pipecat_unavailable on
          /routing and /state, do not run local STT/LLM/TTS, no spoken line.
      Subsequent conversations re-check ready (no process-lifetime sticky
      fallback or sticky unavailable).
      **Mid-chat drop** (track end / ICE failed / media error): bounded
      reconnect (`REACHY_PIPECAT_RECONNECT`, default 2) with backoff,
      logged ERROR on every attempt. If reconnect fails: ERROR log,
      `voice_path=pipecat_unavailable`, write `VERB_SLEEP` (plain) so
      the robot leaves LISTENING and the wake word re-arms. Optional
      spoken `PIPECAT_DROP_LINE`. **Never** sit in a dead chat. **Never**
      silently fall back to local STT/LLM/TTS. Hang-up /
      `terminate_conv` is wrong here — that leaves wake disarmed.
      A close **we** initiated (`close` / hang-up / shutdown / the boot
      probe that opens then closes a session) is not a drop: log INFO,
      do not reconnect, do not sleep. Remote `closed` / `failed` /
      `disconnected` while we did not initiate still call `note_drop`.
      Think cue: fail-closed / pipecat_unavailable skip it entirely (no
      spoken filler). A live pipecat path may tilt the head only; that
      cue ends at first remote audio so it never talks over the reply.
      lan/device without LAN_ONLY / ALLOW_CLOUD = cloud egress, same rule.
      never require a diarizer because this mode was chosen.

voice_mode=diarize
    → configured diarizer (moss batch or nemo stream):
          if available: use THAT backend only
          else: speak DIARIZE_UNAVAILABLE_LINE, log error, block the turn.
      never swap moss ↔ nemo silently.
      never fall back to whisper / tiny.en / unlabeled STT.
      never open the Pipecat runner as a substitute.
```

Spoken lines (stable; tests lock the text):

* Pipecat fallback: `I can't use the fast voice path right now. I'll use the usual voice instead.`
* Pipecat drop (after reconnect exhausted): `The fast voice path dropped. I'll go back to sleep.`
* Diarize blocked: `Speaker-aware mode needs the diarization service, and it isn't available. I won't continue with ordinary transcription.`

## Pipecat transport (LAN probe)

The running service is stock `pipecat.runner.run` with `-t webrtc`.

| Probe | Result |
|---|---|
| `GET /status` | `{"status":"ready","transports":["webrtc"]}` |
| `POST /start` `{"transport":"webrtc","body":{…}}` | `{sessionId}` — no `iceConfig` (host candidates only) |
| `POST /start` `{"transport":"websocket"}` | **400** configured for webrtc only |
| `POST /api/offer` or `/sessions/{id}/api/offer` | `{sdp, type, pc_id}` SDP answer; bot pipeline starts here |
| `PATCH /api/offer` | `{pc_id, candidates:[{candidate,sdp_mid,sdp_mline_index}]}` trickle ICE |
| Media | Opus 48 kHz over WebRTC |
| Clients | One bot per peer connection; multiple clients ok |
| Auth | none |
| UI | bundled `/client/` is the RTVI Pipecat UI |
| Options | `body` (on `/start`) and `request_data` (on `/api/offer`) — **ignored by the live bot** |

There is **no** websocket / protobuf / `/connect` on this service.
The wake-word fast path **must** be a SmallWebRTC client (`aiortc`).
`pipecat-ai` is still not installed on the robot (wheel + extras).

### Live `bot.py` (read-only probe)

Stock `pipecat-ai` 1.14.0, `bot.py -t webrtc`, SmallWebRTC audio-only,
no auth.

| Piece | Live runner |
|---|---|
| STT | Faster-Whisper, OpenAI-style, model `whisper-1` — **not** via LiteLLM |
| LLM | LiteLLM proxy, model group `tiny` — currently a **cloud** model; 8k ctx, 512 max tokens, no tools, one fixed "concise voice assistant" system prompt |
| TTS | Qwen3 VoiceDesign via an audio hub; non-streamed full WAV, resampled to 24 kHz (first audio ~1.4–3.1 s) |
| VAD | Silero defaults (0.7 conf, 0.2 s start/stop); no smart-turn |
| Rates | 16 kHz in, 24 kHz out |
| RTVI | Auto-added by pipecat 1.14 (no custom actions). Present; **not required** for audio-only |
| Modes / personas | **None.** `body` / `request_data` are ignored |
| Diarization | None in this pipeline |

The robot still sends `voice_mode` + persona in `body` / `request_data`
(harmless). Those hints have **no effect** until the server honours
them. Do not treat the runner as a persona switch or a diarizer.

## Client adapter (this phase)

| Piece | Module |
|---|---|
| Mode resolver | `conversation/voice_mode.py` |
| Transport seam | `conversation/pipecat_transport.py` — **`smallwebrtc` first**; `websocket_protobuf` is a reserved name only (NeMo sidecar already uses the codec; the Pipecat runner rejects it) |
| SmallWebRTC client | `conversation/pipecat_client.py` (`aiortc`; optional extra) |
| Mock runner | `conversation/pipecat_mock.py` + `scripts/pipecat_mock_server.py` |
| Diarizer plugin | `conversation/diarizer.py` |
| MOSS batch + parser | `conversation/moss_diarize.py` |
| NeMo stream (existing) | `conversation/live_diarize.py` |
| Wire codec (NeMo) | `conversation/pipecat_codec.py` |

Handshake the client performs (host ICE only unless the runner returns
`iceConfig` **and** cloud ICE is allowed):

1. `GET /status` — refuse if `webrtc` is not listed.
2. `POST /start` with `transport=webrtc` and `body={voice_mode, persona, …}`.
3. Create an `RTCPeerConnection` with `iceServers=[]` (host-only).
   aiortc treats `iceServers=None` as Google STUN; leftover STUN retries
   after a 0.7 s host connect have hit aioice `InvalidStateError`
   (`stun.py` `__retry`) at +12 s and dropped media at +37 s. Runner
   `iceConfig` is used only when scope is `cloud` or
   `REACHY_PIPECAT_ALLOW_CLOUD=1`.
4. Add a send audio track (PCM resampled 16 kHz → 48 kHz; Opus by the
   stack). `recv()` must not await the mic queue — under Pi load a 20 ms
   wait overruns the encoder tick and the server drops the track.
   Then `createDataChannel("chat", ordered=True)` **before**
   `createOffer` so the SDP includes `m=application`. A channel failure
   is logged ERROR and does not fail audio. ICE / connection / data
   channel state changes log INFO.
5. `POST /api/offer` (or `/sessions/{sessionId}/api/offer`) with
   `{sdp, type:"offer", request_data}` once a host ICE candidate is in
   (do not wait for a full STUN gather on a LAN). Apply the remote
   answer only after `setLocalDescription` has finished.
6. `PATCH /api/offer` with gathered **real** host candidates
   (`{candidate, sdp_mid, sdp_mline_index}`; SDP without a `candidate:`
   prefix; mid/index always str/int). **Stop trickling once connected.**
   Never send the empty end-of-candidates marker (Pipecat 1.14.0 500s;
   the official JS client also skips it). Cancel leftover ICE gather
   after `connected` so a late STUN retry cannot poison the peer.
7. Ready means the peer is `connected` (or has no ICE state in tests),
   not merely "PATCH returned 200". Ready is **not** gated on the data
   channel.
8. Stream mic; play inbound audio. RTVI is present on the runner but
   not required for audio-only. A remote track end or ICE
   failed/closed is `note_drop` (state `disconnected`, reopenable) —
   not a user `closed`. Pump: bounded reconnect, else `VERB_SLEEP`.

`aiortc` is an optional extra (`[webrtc]`). Unset
`REACHY_PIPECAT_ENABLED` means the extra is never imported on the
default path.

### Exercise without the LAN

```
# extra: pip install -e '.[webrtc]'   # aiortc
python scripts/pipecat_mock_server.py --port 18186

REACHY_PIPECAT_ENABLED=1 \
REACHY_PIPECAT_URL=http://127.0.0.1:18186 \
  python -m pytest tests/unit/conversation/test_pipecat_client.py \
                   tests/unit/conversation/test_pipecat_mock_server.py \
                   tests/unit/conversation/test_pipecat_transport.py -q
```

The mock implements `GET /status`, `POST /start`, `POST /api/offer`,
`PATCH /api/offer` with `aiortc` (host ICE only). No robot motors, no
room mic, no camera.

## Phase 2 leftovers

1. When (if) the remote `bot.py` will honour `body` / `request_data`
   for mode / persona. Until then those fields are best-effort only.
2. Whether the LiteLLM `tiny` group will be remapped to a LAN model
   (required before setting `REACHY_PIPECAT_LAN_ONLY`).
3. NeMo streaming ports once that container is back (env only).
4. Real-robot SmallWebRTC check (headless pass is not a sign-off).

### Auto voice backend

In Reachy’s **Settings → Audio & voice → Voice backend**, select **Auto (Pipecat server)**. Auto takes precedence over stale per-wake backend settings. It checks the configured `REACHY_PIPECAT_URL` at the start of a conversation. Settings shows the pipeline list and selected entry from the last successful connection. Pipecat controls the speech recognition, LLM and speech synthesis models.

The configured server must advertise WebRTC at `/status`. If it returns 404 for the catalog endpoint, Auto uses its existing default WebRTC pipeline. If discovery is refused, malformed, or advertises no active pipeline, Auto reports Pipecat unavailable. It keeps the configured processing scope and does not search the network or switch to another speech backend. The manual voice modes remain available.

A fresh apps environment needs the package’s `webrtc` extra for Auto. Apps environments that already have aiortc can use the same wheel without changing the SDK.

While the Settings page is open in Auto, it refreshes the Pipecat status every four seconds. It reports configuration, discovery, session startup, WebRTC audio and disconnect problems. Errors explicitly sent by Pipecat show a short pipeline error. Detailed provider exceptions remain in server logs.
