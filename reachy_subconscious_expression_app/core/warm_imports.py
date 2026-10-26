"""Import the heavy chat/vision modules at guardian boot (#201).

Python imports of large C-extension packages hold the GIL for hundreds of
milliseconds at a time. The guardian's wake mic reads a dsnoop device whose
buffer tops out at 48 ms, so any such stall drops mic audio. Live evidence
(2026-10-26): the first chat after a guardian restart lost 3350 ms of the
wake pre-roll while the conv app imported, and ~3 s of conversation audio
when ``ultralytics``/``torch`` imported mid-chat; the second chat in the same
process lost 14 ms. Modules are never unloaded, so importing them once at
boot (asleep, nobody talking) moves the cost without adding steady-state RAM
beyond what the first chat would add anyway.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from typing import Callable, Iterable

log = logging.getLogger(__name__)

# Order: what a chat needs first, then vision (guard pose / look-at).
WARM_MODULES: tuple[str, ...] = (
    "aiortc",
    "openai",
    "reachy_mini_conversation_app.openai_realtime",
    "reachy_mini_conversation_app.main",
    "reachy_mini_conversation_app.console",
    "reachy_mini_conversation_app.moves",
    "reachy_subconscious_expression_app.conscious.conv_manager",
    "reachy_subconscious_expression_app.conversation.pipecat_client",
    "torch",
    "ultralytics",
    # #202: the package resolves YOLO lazily via ``import_module`` here;
    # warming only ``ultralytics`` left this (the heavy part) to mid-chat.
    "ultralytics.models",
)


def warm(
    modules: Iterable[str] = WARM_MODULES,
    *,
    importer: Callable[[str], object] = importlib.import_module,
) -> dict[str, float | None]:
    """Import each module; return seconds per module (None = failed)."""
    out: dict[str, float | None] = {}
    t0 = time.monotonic()
    for name in modules:
        t = time.monotonic()
        try:
            importer(name)
        except Exception as exc:  # noqa: BLE001 - report, keep going
            out[name] = None
            log.warning(
                "warm imports: %s failed (%s: %s); it will import (and stall "
                "the mic) at first use instead", name, type(exc).__name__, exc,
            )
            continue
        out[name] = time.monotonic() - t
    ok = sum(1 for v in out.values() if v is not None)
    slow = sorted(((v, k) for k, v in out.items() if v is not None), reverse=True)[:3]
    log.info(
        "warm imports: %d/%d modules in %.1f s (slowest: %s)",
        ok, len(out), time.monotonic() - t0,
        ", ".join(f"{k} {v:.1f}s" for v, k in slow) or "none",
    )
    return out


def start_background(
    modules: Iterable[str] = WARM_MODULES,
    *,
    importer: Callable[[str], object] = importlib.import_module,
) -> threading.Thread:
    mods = tuple(modules)
    t = threading.Thread(
        target=warm, args=(mods,), kwargs={"importer": importer},
        name="warm-imports", daemon=True,
    )
    t.start()
    return t


def boot_warmup() -> threading.Thread:
    """Guardian boot hook (patched out in unit tests)."""
    log.info("warm imports: starting %d heavy modules at boot (the wake mic "
             "may drop audio until this finishes)", len(WARM_MODULES))
    return start_background(WARM_MODULES)
