# On-device chat LLM

On-device mode replies through a local OpenAI-compatible server on the
robot — typically llama.cpp `llama-server` with `--jinja`. This repo does
not vendor binaries or GGUF files.

## Recommended model

- **Qwen3-0.6B Q4_K_M** (~397 MB)
- Source: `unsloth/Qwen3-0.6B-GGUF`
- Context: about 4096 tokens

A 0.6B Q4 model can prefill a short prompt on a 4-core A72. Keep the
device tool list and system prompt small (`REACHY_DEVICE_LLM_TOOLS`,
`REACHY_DEVICE_LLM_MAX_TOKENS`).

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
REACHY_DEVICE_LLM_NO_THINK=1
```

The model id must match whatever `llama-server` advertises. URL and
model come from env on the robot; there are no hosts in git.

## First-token timeout

On-device prefill is slower than the LAN proxy. Default first-content
budget is 25 s (`REACHY_DEVICE_LLM_FIRST_CONTENT_S`). LAN/cloud stay on
`LOCAL_LLM_FIRST_CONTENT_S` (12 s).
