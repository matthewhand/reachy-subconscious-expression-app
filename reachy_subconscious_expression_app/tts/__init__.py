"""TTS engine layer.

Three engines: espeak (error-fallback only), piper (neural), supertonic (neural).
Selectable via env var REACHY_TTS_ENGINE or the WebUI Voice tab.

The motor-safety contract: TTS engines synthesize to a wav file, then `aplay`
plays it through `plug:reachymini_audio_sink`. No ReachyMini context needed,
so this path does not require the motor lock.
"""

from .engines import (
    DEFAULT_ENGINE,
    ENGINES,
    TTSEngine,
    get_engine,
    list_voices,
    speak,
)

__all__ = [
    "DEFAULT_ENGINE",
    "ENGINES",
    "TTSEngine",
    "get_engine",
    "list_voices",
    "speak",
]
