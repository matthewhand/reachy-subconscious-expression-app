"""Wake-word model registry.

Scans the bundled `models/` directory for `.json` + matching `.tflite` pairs,
classifies each as microWakeWord or openWakeWord based on the JSON `type`
field, and provides a uniform `load(name)` factory.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional

log = logging.getLogger("wakewords")

MODELS_DIR = Path(__file__).resolve().parent / "models"

Library = Literal["microWakeWord", "openWakeWord"]

# Default selected model when nothing is configured.
DEFAULT_WAKE = "okay_nabu"
# Always-on stop-word; not selectable.
STOP_WORD_NAME = "stop"


@dataclass(frozen=True)
class WakeModel:
    name: str
    library: Library
    config_path: Path
    weights_path: Path
    is_stop_word: bool

    @property
    def description(self) -> str:
        try:
            cfg = json.loads(self.config_path.read_text())
            return cfg.get("description") or cfg.get("wake_word") or self.name
        except Exception:
            return self.name


def _classify_library(json_path: Path) -> Library:
    """Map the JSON `type` field to one of our two supported library tags.

    Bundled models ship with `type: "micro"` (esphome / pymicro_features
    convention) and the openWakeWord export uses `type: "openWakeWord"`.
    Older microWakeWord exports might use `type: "microWakeWord"`. All three
    short forms map cleanly here; anything else logs WARN + defaults to
    microWakeWord (the safer fallback since that's what the bundled set is).
    """
    try:
        cfg = json.loads(json_path.read_text())
        kind = (cfg.get("type") or "").strip()
        if kind in ("micro", "microWakeWord"):
            return "microWakeWord"
        if kind in ("open", "openWakeWord"):
            return "openWakeWord"
        log.warning(
            "unknown type=%r in %s — defaulting to microWakeWord",
            kind, json_path,
        )
    except Exception as e:
        log.warning("could not parse %s: %s", json_path, e)
    return "microWakeWord"


def list_models(models_dir: Path = MODELS_DIR, library: Optional[str] = None) -> dict[str, WakeModel]:
    """Discover all bundled models keyed by name.

    If library given (from effective_library()), only return models whose
    declared library matches the configurable preference.
    """
    if not models_dir.exists():
        log.warning("models dir %s does not exist", models_dir)
        return {}
    out: dict[str, WakeModel] = {}
    json_paths = list(models_dir.glob("*.json"))
    if library == "openWakeWord":
        json_paths += list((models_dir / "openWakeWord").glob("*.json"))
    for json_path in sorted(json_paths):
        name = json_path.stem
        if name == "openWakeWord":
            continue  # subdir data, not a model name
        weights = models_dir / f"{name}.tflite"
        if not weights.exists():
            # for open sub, weights may be in sub too
            weights = json_path.with_suffix(".tflite")
            if not weights.exists():
                log.warning("model %s missing .tflite weights; skipping", name)
                continue
        lib = _classify_library(json_path)
        if library is not None and lib != library:
            continue
        out[name] = WakeModel(
            name=name,
            library=lib,
            config_path=json_path,
            weights_path=weights,
            is_stop_word=(name == STOP_WORD_NAME),
        )
    return out


def load(name: str, models_dir: Path = MODELS_DIR):
    """Load and return a runtime detector for the named model.

    For microWakeWord: returns a MicroWakeWord with .process_streaming(features).
    For openWakeWord:  returns an OpenWakeWord with similar streaming API.
    The global library pref (from armed_set) is used to filter which names
    are resolved/armed; per-model type still determines the exact loader.
    Raises ValueError if name is unknown.
    """
    models = list_models(models_dir)
    if name not in models:
        raise ValueError(f"unknown wake model {name!r}; have {sorted(models)}")
    m = models[name]
    if m.library == "microWakeWord":
        from pymicro_wakeword import MicroWakeWord
        return MicroWakeWord.from_config(m.config_path)
    from pyopen_wakeword import OpenWakeWord
    # weights may be in subdir for open models
    wpath = m.weights_path if m.weights_path.exists() else m.config_path.with_suffix(".tflite")
    return OpenWakeWord.from_model(wpath)
