#!/usr/bin/env python3
"""Launch the conversation app (v0.6.2 from ~/refs clone) WITHOUT motor control.

Stage 1 of the transcript -> motion pipeline.

The stock conversation app drives motors via two background threads:
  * MovementManager  (executes the dance/emotion move queue)
  * HeadWobbler      (speech-synced head motion)
Both are no-op'd here BEFORE the app starts them, so the subconscious-body
service remains the SOLE motor owner. This is what prevents a repeat of the
2026-05-16 dual-motor-owner incident (M11). The conv app keeps its ReachyMini
connection for audio/STT/talk-back; it just never commands the motors.

Run with the refs v0.6.2 package on PYTHONPATH so the HF (no-key) realtime
backend is available, using the apps_venv interpreter for its installed deps:

  PYTHONPATH="$HOME/refs/reachy_mini_conversation_app/src" \
    /venvs/apps_venv/bin/python \
    /home/pollen/reachy-subconscious-expression-app/bin/conv_motorless.py --no-camera

The default backend is Hugging Face in "deployed" mode (Pollen-hosted realtime
proxy), which uses the cached HF token at ~/.cache/huggingface/token -- no API
key required.
"""

from __future__ import annotations

import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)-7s conv_motorless | %(message)s",
)
log = logging.getLogger("conv_motorless")


def _suppress_motor_threads() -> None:
    """Replace the two motor-driving thread starters with no-ops."""
    import reachy_mini_conversation_app.audio.head_wobbler as hw
    import reachy_mini_conversation_app.moves as moves

    def _suppressed_mm_start(self, *a, **k):  # type: ignore[no-untyped-def]
        log.warning("MovementManager.start() SUPPRESSED (motor-free mode)")

    def _suppressed_hw_start(self, *a, **k):  # type: ignore[no-untyped-def]
        log.warning("HeadWobbler.start() SUPPRESSED (motor-free mode)")

    moves.MovementManager.start = _suppressed_mm_start  # type: ignore[assignment]
    hw.HeadWobbler.start = _suppressed_hw_start  # type: ignore[assignment]


# Human-readable display names for the three known realtime providers. Kept
# here (not imported from the conv package) so this mapping is testable in the
# apps_venv where reachy_mini_conversation_app is NOT installed.
_BACKEND_DISPLAY = {
    "huggingface": "Hugging Face",
    "openai": "OpenAI Realtime",
    "gemini": "Gemini Live",
}


def _resolve_backend_identity(provider: str) -> dict:
    """Map a backend provider id to its publishable identity.

    Pure helper — does NOT import the conv package. Unknown providers get a
    display name equal to the raw provider string.
    """
    provider = str(provider)
    return {
        "backend": provider,
        "display": _BACKEND_DISPLAY.get(provider, provider),
    }


def _publish_backend_identity(
    provider: str, *, model: str | None = None, connection_mode: str | None = None
) -> None:
    """Best-effort publish of the active realtime backend identity for the
    WebUI. Never raises (the conv app must still launch if /tmp is unhappy)."""
    try:
        from reachy_subconscious_expression_app.core import live_contracts

        ident = _resolve_backend_identity(provider)
        live_contracts.write_conv_backend(
            backend=ident["backend"],
            display=ident["display"],
            model=model,
            connection_mode=connection_mode,
        )
    except Exception:
        log.debug("backend identity publish failed", exc_info=True)


def main() -> int:
    import os

    import reachy_mini_conversation_app as pkg

    log.info("conv app package: %s", getattr(pkg, "__file__", "?"))
    _suppress_motor_threads()

    from reachy_mini_conversation_app.config import DEFAULT_BACKEND_PROVIDER
    from reachy_mini_conversation_app.main import run
    from reachy_mini_conversation_app.utils import parse_args

    args, _ = parse_args()

    # Resolve which realtime backend is active. The conv app reads these from
    # env (BACKEND_PROVIDER / MODEL_NAME); fall back to the package default.
    provider = os.environ.get("BACKEND_PROVIDER") or DEFAULT_BACKEND_PROVIDER
    model = os.environ.get("MODEL_NAME") or None
    connection_mode = (
        os.environ.get("HF_REALTIME_CONNECTION_MODE") or None
    )
    _publish_backend_identity(provider, model=model, connection_mode=connection_mode)

    # Publish our PID so the WebUI's terminate-conversation route can find us.
    from reachy_subconscious_expression_app.core import live_contracts

    try:
        live_contracts.write_conv_pid()
    except Exception:
        log.debug("conv pid publish failed", exc_info=True)

    log.info(
        "launching conv app MOTOR-FREE (movement+wobbler suppressed); backend=%s model=%s mode=%s",
        provider,
        model,
        connection_mode,
    )
    try:
        run(args)
    finally:
        try:
            live_contracts.clear_conv_pid()
        except Exception:
            log.debug("conv pid clear failed", exc_info=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
