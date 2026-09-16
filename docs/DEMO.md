# Hosted demo (mocked robot)

Run the operator WebUI **without a Reachy Mini, guardian, or daemon**.
Control POSTs mutate isolated files in this process. Banner: **DEMO**.

GitHub: [#30](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/30).

## Operator notes

- Open `/glance`. Sleep / Guard / e-stop change the **DEMO** snapshot only.
- Camera stills are bundled robot renders (`static/mode-poses/`), not a live room.
- Do not screenshot a live robot camera into docs — home interiors and LAN
  paths (`/home/<user>/…`) must not land in git.

## Local

```bash
python -m reachy_subconscious_expression_app.webui --demo --host 127.0.0.1 --port 8082
# open http://127.0.0.1:8082/glance
```

Equivalent: `REACHY_DEMO=1`. State lives under `$TMPDIR/reachy-demo/` (override
`REACHY_DEMO_DIR`) so a demo on the robot box **cannot** clobber live `/tmp/reachy-*`.

Auth is `REACHY_AUTH_MODE=off`. Integrations and TLS are off. Do not point
`--demo` at a public IP if you need a token; set `REACHY_TOKEN` and
`REACHY_AUTH_MODE=enforce` yourself.

## Docker

```bash
docker build -t reachy-demo -f Dockerfile.demo .
docker run --rm -p 8082:8082 reachy-demo
```

Hugging Face / Fly: map container port **8082** (or pass `--port 7860` and
publish that). Image CMD is `--demo --host 0.0.0.0`.

## What is mocked

| Surface | Demo behaviour |
|---------|----------------|
| Sleep / Wake / Guard / e-stop | In-process guardian snapshot + still JPEG |
| Camera | Bundled `static/mode-poses/*.jpg` |
| `/ws/state` | Reads the seeded snapshot (1 Hz) |
| Conversation LLM / TTS / mic | Not started |

## What is not

Real motors, Breeze TTS, Hugging Face realtime, Guard gallery from a camera.
Those stay for a later demo slice.
