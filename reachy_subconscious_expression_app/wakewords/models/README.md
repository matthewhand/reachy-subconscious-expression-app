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

The guardian's `WakeWordListener` (per the M7 sweep) currently loads ONLY ONE
model at a time — whichever is passed as the `wake_model` constructor arg,
defaulting to `okay_nabu`. The other 8 models are bundled but inert until
multi-model loading + per-wake-id persona routing is wired up. The M26 sweep
flagged this as the "wake-word → persona binding promised in docstring but
not implemented end-to-end" gap.

The `stop` model is loaded by no runtime path despite shipping here.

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
