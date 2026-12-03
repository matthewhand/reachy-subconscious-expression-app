from __future__ import annotations

import os
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def auto_pipecat_requested() -> bool:
    """Whether the active wake/session mode delegates voice to Pipecat."""
    from . import voice_mode

    return voice_mode.current() == voice_mode.MODE_AUTO


def get_realtime_handler(deps: Any, gradio_mode: bool = False, instance_path: Optional[str] = None):
    """
    Returns the appropriate realtime handler based on CONVERSATION_BACKEND env var.
    Supported values: local, local_pipeline, huggingface, openai, gemini
    """
    backend = (os.getenv("CONVERSATION_BACKEND") or "").lower().strip()
    if not backend:
        logger.warning(
            "CONVERSATION_BACKEND unset; using huggingface "
            "(will not silently pick the stock OpenAI handler)"
        )
        backend = "huggingface"

    try:
        from ..core.processing_scope import prefer_local_pipeline
        if (auto_pipecat_requested() or prefer_local_pipeline()) and backend not in (
            "local", "local_pipeline"
        ):
            logger.info(
                "voice routing selects local handler (was %s)", backend,
            )
            backend = "local_pipeline"
    except Exception:
        pass

    if backend in ("local", "local_pipeline"):
        from .local_pipeline import LocalPipelineHandler
        logger.info("Using Local Pipeline backend")
        return LocalPipelineHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    if backend == "huggingface":
        from .huggingface_realtime import HuggingFaceRealtimeHandler
        logger.info("Using HuggingFace Realtime backend")
        return HuggingFaceRealtimeHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    if backend == "gemini":
        from reachy_mini_conversation_app.gemini_live import GeminiLiveHandler
        logger.info("Using Gemini Live backend")
        return GeminiLiveHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    if backend == "openai":
        from reachy_mini_conversation_app.openai_realtime import OpenaiRealtimeHandler
        logger.info("Using OpenAI Realtime backend (explicit CONVERSATION_BACKEND=openai)")
        return OpenaiRealtimeHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    raise ValueError(
        f"unknown CONVERSATION_BACKEND={backend!r}; "
        "expected local, local_pipeline, huggingface, gemini, or openai"
    )


# ============================================================
# Dynamic handler class selection for conv_inject
# ============================================================

def get_handler_module_class() -> tuple[str, str]:
    """
    Returns (module_name, class_name) based on CONVERSATION_BACKEND.
    Used by conv_inject.py to know which realtime handler classes to wrap.
    """
    backend = (os.getenv("CONVERSATION_BACKEND") or "").lower().strip() or "huggingface"
    try:
        from ..core.processing_scope import prefer_local_pipeline
        if (auto_pipecat_requested() or prefer_local_pipeline()) and backend not in (
            "local", "local_pipeline"
        ):
            backend = "local_pipeline"
    except Exception:
        pass

    if backend in ("local", "local_pipeline"):
        return (
            "reachy_subconscious_expression_app.conversation.local_pipeline",
            "LocalPipelineHandler",
        )
    if backend == "huggingface":
        return (
            "reachy_subconscious_expression_app.conversation.huggingface_realtime",
            "HuggingFaceRealtimeHandler",
        )
    if backend == "gemini":
        return (
            "reachy_mini_conversation_app.gemini_live",
            "GeminiLiveHandler",
        )
    if backend == "openai":
        return (
            "reachy_mini_conversation_app.openai_realtime",
            "OpenaiRealtimeHandler",
        )
    raise ValueError(
        f"unknown CONVERSATION_BACKEND={backend!r}; "
        "expected local, local_pipeline, huggingface, gemini, or openai"
    )
