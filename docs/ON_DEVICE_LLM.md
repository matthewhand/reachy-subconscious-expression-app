# On-device chat LLM

On-device mode replies through a local OpenAI-compatible server on the
robot — typically llama.cpp `llama-server` with `--jinja`. This repo does
not vendor binaries or GGUF files.

## Recommended model

- **Qwen3-0.6B Q4_K_M** (~397 MB)
- Source: `unsloth/Qwen3-0.6B-GGUF`
- Context: about 4096 tokens

On a 4-core A72, Qwen3-0.6B Q4_K_M via `llama-server` prefills under
10 tok/s and generates 1–3 tok/s. 25 tools meant ~145 s to the first
token (and tool calls failed); 5 tools meant ~40 s cold. Defaults stay
tiny: at most three tools (`go_to_sleep`, `stop`, `set_volume`), a
system prompt under ~150 tokens, `REACHY_DEVICE_LLM_MAX_TOKENS=60`,
and thinking off.

## Run `llama-server`

Download the GGUF into a directory you choose (not committed). Bind the
server to loopback only:

```bash
llama-server \
  --jinja \
  --host localhost \
  --port 8080 \
  -m /path/to/Qwen3-0.6B-Q4_K_M.gguf \
  -c 4096
```

Replace `/path/to/…` with the path on the robot. Do not commit model
files.

A sample systemd user unit lives at
`deploy/reachy-device-llm.service.example`. Copy it, fill the
placeholders, and enable it as a user unit.

## App env (robot only — never commit)

```
REACHY_DEVICE_LLM_URL=http://localhost:8080/v1
REACHY_DEVICE_LLM_MODEL=qwen3-0.6b
REACHY_DEVICE_LLM_FIRST_CONTENT_S=25
```

The model id must match whatever `llama-server` advertises. URL and
model come from env on the robot; there are no hosts in git.

Optional overrides (robot only):

| Env | Default |
|---|---|
| `REACHY_DEVICE_LLM_TOOLS` | `go_to_sleep,stop,set_volume` (replaces the default when set; `set_volume` matches `set_volume_preference`) |
| `REACHY_DEVICE_LLM_MAX_TOKENS` | `60` |
| `REACHY_DEVICE_LLM_ENABLE_THINKING` | unset — thinking off. Set to enable. |

Thinking off sends both `reasoning_effort: "none"` and
`chat_template_kwargs.enable_thinking=false` (both work on
`llama-server`). The older `REACHY_DEVICE_LLM_NO_THINK=1` is still
honoured; `=0` opts thinking back in.

## Prompt-cache prefix

llama.cpp caches a byte-stable prefix. The device payload puts `tools`
before `messages`, and the system prompt is a fixed string (no
clock, no speaker tags, no turn-specific text). History is appended
after that prefix. A cached-prefix first token was about 1 s vs ~40 s
cold on the A72.

## Sleep / stop without a tool call

The 0.6B model often fails to call tools. There is **no** working
non-LLM fast path today: the wake-word `stop` detector does not end a
local-pipeline turn (the listener hook is still unwired), and the
pipeline does not intercept the transcript. Do not add keyword
matching on the chat text. See `ROADMAP.md`.

## First-token timeout

On-device prefill is slower than the LAN proxy. Default first-content
budget is 25 s (`REACHY_DEVICE_LLM_FIRST_CONTENT_S`). LAN/cloud stay on
`LOCAL_LLM_FIRST_CONTENT_S` (12 s).
