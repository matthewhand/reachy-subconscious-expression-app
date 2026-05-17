# Wake-word models

Nine `.tflite` + `.json` model pairs are **bundled** in this directory — they
ship with the repo, no download step. Source: [esphome/micro-wake-word-models](https://github.com/esphome/micro-wake-word-models).
Format: microWakeWord (esphome / pymicro_features convention).

## Bundled models

| Filename stem | Wake phrase | Persona it summons (M26) |
|---|---|---|
| `okay_nabu`         | "Okay Nabu"          | Nabu (default) |
| `alexa`             | "Alexa"              | Lex |
| `hey_luna`          | "Hey Luna"           | Luna |
| `hey_mycroft`       | "Hey Mycroft"        | Mycroft |
| `okay_computer`     | "Okay Computer"      | Computer |
| `hey_home_assistant`| "Hey Home Assistant" | Casey |
| `choo_choo_homie`   | "Choo Choo Homie"    | Homie |
| `hey_monster`       | "Hey Monster"        | Boris |
| `stop`              | "Stop"               | (interrupt — not yet wired into the runtime per the M7 sweep) |

## Current runtime behaviour

The guardian's `WakeWordListener` accepts EITHER a single model name (legacy)
OR a list of names, and loads **all configured models in parallel** off the
same mic + feature-extraction pipeline (one `sounddevice.InputStream`, one
`MicroFrontend`, one fan-out per audio frame). A single global
`COOLDOWN_S = 1.5s` window suppresses double-fire across the whole detector
pool — first model to trigger an utterance wins, and the actual triggering
model name is passed to the `on_detected(model_name, score)` callback.

**Default pair**: `okay_nabu` + `okay_computer`. The pair exists so the user
has a fallback wake phrase when their primary is hard to enunciate.

**Override via env** (CSV):

```
REACHY_WAKE_MODELS=hey_mycroft,okay_nabu     # custom pair
REACHY_WAKE_MODELS=hey_luna                   # single model
REACHY_WAKE_MODELS=                           # unset / empty → default pair
```

Unknown names log a WARN and are dropped from the pool. If EVERY name in the
CSV is unknown, the listener falls back to `okay_nabu` so it still starts.
Per-model load failures (e.g. corrupt `.tflite`) are likewise warn + skip —
one bad model never aborts the listener. If every model fails to load, the
loop logs an error and exits.

The `stop` model is still loaded by no runtime path despite shipping here
(reserved for M8+ stop-on-voice).

## openWakeWord (not bundled, not currently used)

The sibling subdirectory `openWakeWord/` ships a handful of openWakeWord
`.tflite` files (alexa_v0.1, hey_jarvis_v0.1, hey_reachy) but those are
**unreachable** — `list_models()` only globs the top-level dir. Treat that
subdir as scratch space until/unless openWakeWord support is wired.

## Refreshing or adding a model

There is **no auto-download**. To add a new wake word:

```sh
# from the repo root
curl -fsSL "https://github.com/esphome/micro-wake-word-models/raw/main/models/v2/<name>.tflite" \
  -o reachy_subconscious_expression_app/wakewords/models/<name>.tflite
curl -fsSL "https://github.com/esphome/micro-wake-word-models/raw/main/models/v2/<name>.json" \
  -o reachy_subconscious_expression_app/wakewords/models/<name>.json
```

The library tag (`microWakeWord` vs `openWakeWord`) is auto-classified
from the JSON `type` field by `wakewords/registry.py:_classify_library`.
Anything not in `{"micro","microWakeWord","open","openWakeWord"}` logs a
warning and defaults to microWakeWord.
