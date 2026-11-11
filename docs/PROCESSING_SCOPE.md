# Processing scope (device / LAN / cloud)

One setting, `processing_scope`, chooses where Reachy may run speech and
chat. Default is **`lan`**. An explicitly saved user choice still wins.

| Value | Meaning |
|---|---|
| `device` | This robot only. Chat uses the on-device OpenAI-compatible server when `REACHY_DEVICE_LLM_MODEL` is set (see [ON_DEVICE_LLM.md](ON_DEVICE_LLM.md)). STT is onboard tiny.en. TTS is piper / espeak. No outbound LAN or cloud calls. |
| `lan` | On-device plus a home-LAN **LiteLLM proxy** for chat, STT and TTS. Never cloud. If the proxy is down, fall back to existing LAN services, then onboard STT / piper / the device LLM. |
| `cloud` | Today's mix (`LOCAL_LLM_*`, Hugging Face expression, remote models). |

Persisted in `user-settings.json` (`REACHY_USER_SETTINGS_FILE`). Process
override: `REACHY_PROCESSING_SCOPE`. Live: the resolver re-reads the
file, so Settings and the voice tool apply on the next turn without a
process restart. Switching the conversation *backend class* (Hugging
Face Realtime vs local pipeline) still takes effect at the next hang-up
/ new chat.

No hosts or keys live in this setting. The web UI must not open LAN
sockets itself. Endpoints come only from env on the robot.

## How to set it

- Settings → Audio & voice → Processing scope (On-device / LAN / Cloud radios). LAN is preselected when nothing is saved.
- Voice: `set_processing_scope` (`device` / `lan` / `cloud`) — no phrase list
- `/config/processing_scope` PUT `{ "scope": "lan" }`
- `/state` shows `processing_scope` and `processing_plan` (per-stage class: device / lan / cloud / unavailable). Plan reasons never include hosts.

## LiteLLM proxy (LAN)

LAN chat, STT and TTS go through **one** OpenAI-compatible proxy. The
LAN model ids are **aliases defined in the LiteLLM config** on the
proxy (a local-only alias such as `lan`). This app does not talk to LM
Studio directly.

Set a base URL with any one of:

- `REACHY_LAN_BASE_URL`
- `REACHY_LAN_PROXY_URL`
- `REACHY_LAN_LLM_URL`

Example shape: `http://<lan-proxy-host>:8000/v1`

| Env | Role |
|---|---|
| `REACHY_LAN_LLM_MODEL` | Chat alias (e.g. `lan`) |
| `REACHY_LAN_LLM_MODELS` | Optional allow-list of LAN aliases |
| `REACHY_LAN_LLM_FALLBACK_MODEL` | Optional second LAN alias |
| `REACHY_LAN_STT_MODEL` | STT alias (`POST …/v1/audio/transcriptions`) |
| `REACHY_LAN_TTS_MODEL` | TTS alias (`POST …/v1/audio/speech`) |
| `REACHY_LAN_TTS_VOICE` | TTS voice alias |
| `REACHY_LAN_PROXY_KEY_ENV` | **Name** of the env var that holds the proxy key (never log the key) |
| `REACHY_LAN_LLM_NO_THINK` | Optional. When set, send top-level `reasoning_effort: "none"` plus `allowed_openai_params` so LiteLLM forwards it. Off by default — the proxy alias can handle thinking. |

Speaker tags (`[Sxx]`, `<speaker_N>`) are unchanged. NeMo diarize stays
a separate LAN service. The optional Pipecat runner is the `pipecat`
stage (SmallWebRTC; see [pipecat-integration.md](pipecat-integration.md)).
A LAN Pipecat URL is **not** enough: the live runner's LLM can be a
cloud model, so `pipecat_fast` is treated as cloud egress under
`lan` / `device` unless `REACHY_PIPECAT_LAN_ONLY=1` (only set after
verifying the server uses LAN-only models).

The "no cloud in LAN" guarantee is: the alias is local-only on the
proxy, plus the allow-list / configured LAN model. Destination is
classified from the URL (loopback = device, private / `.local` = lan,
else cloud), never from the model name.

If the proxy env is unset, LAN keeps today's moss / sanotts URLs when
those URLs classify as lan. Failures fall back to onboard tiny.en, piper,
and the device LLM — never to cloud.

## On-device chat

See [ON_DEVICE_LLM.md](ON_DEVICE_LLM.md). Device mode uses only
`REACHY_DEVICE_LLM_URL` (default `http://localhost:<port>/v1`) and
`REACHY_DEVICE_LLM_MODEL`. Defaults from the A72 benchmark: at most
two tools (`go_to_sleep`, `set_volume_preference`; override with
`REACHY_DEVICE_LLM_TOOLS`), a short byte-stable system prompt (tools
placed before the growing history), `REACHY_DEVICE_LLM_MAX_TOKENS=60`,
and thinking off (`reasoning_effort: "none"` plus
`chat_template_kwargs.enable_thinking=false`). Opt thinking back in
with `REACHY_DEVICE_LLM_ENABLE_THINKING`. Sleep/stop is tool-call only
until a non-LLM path is wired — no transcript keyword matching.

## Expression LLM

Uses the LAN proxy chat alias in lan mode, the device endpoint in
device mode (or skips if unset), and Hugging Face in cloud mode.

## Audit (2026-10-24, updated)

| Stage | LAN | Device | Cloud |
|---|---|---|---|
| Wake word | on-device | on-device | on-device |
| VAD | on-device | on-device | on-device |
| STT | LiteLLM proxy, else moss, else onboard | onboard tiny.en | today's remote mix |
| Diarization | LAN moss / NeMo | none | LAN + optional |
| Chat LLM | proxy alias, then device LLM | on-device llama-server | `LOCAL_LLM_*` + cloud fallback |
| Expression LLM | proxy alias | device endpoint or skip | Hugging Face |
| TTS / wake acks | proxy speech, else sanotts, else piper | piper / espeak | today's mix |
| Vision / pose | on-device | on-device | on-device |
| MCP / HA | LAN bridges | skipped | current mix |
| Pipecat | blocked (cloud egress) unless `REACHY_PIPECAT_LAN_ONLY=1` | blocked | allowed (cloud LLM hop ok) |

## Live vs restart

| Surface | Live? |
|---|---|
| STT / chat LLM / TTS HTTP / expression / MCP install / wake-ack engine | yes, next call |
| Hugging Face / Gemini / OpenAI *realtime backend class* | next conversation |
| Process-wide HTTP clients already open | next request |

## Tests

```
python3 -m pytest tests/unit/core/test_processing_scope.py \
  tests/unit/core/test_lan_proxy_routing.py \
  tests/unit/core/test_no_private_ip_literals.py \
  tests/unit/conversation/test_processing_scope_pipeline.py \
  tests/unit/conscious/test_processing_scope_tool.py \
  tests/unit/subconscious/test_expression_llm_scope.py \
  tests/webui/test_processing_scope_settings.py -q
```
