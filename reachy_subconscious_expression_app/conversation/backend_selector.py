from __future__ import annotations

import os
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def get_realtime_handler(deps: Any, gradio_mode: bool = False, instance_path: Optional[str] = None):
    """
    Returns the appropriate realtime handler based on CONVERSATION_BACKEND env var.
    Supported values: huggingface, openai, gemini
    """
    backend = os.getenv("CONVERSATION_BACKEND", "openai").lower().strip()
    
    SUPPORTED_BACKENDS = {"huggingface", "openai", "gemini"}
    if backend not in SUPPORTED_BACKENDS:
        logger.warning(
            "CONVERSATION_BACKEND=%r is not recognized (supported: %s). "
            "Falling back to 'openai' backend.",
            backend, ", ".join(sorted(SUPPORTED_BACKENDS))
        )
        backend = "openai"

    if backend == "huggingface":
        from .huggingface_realtime import HuggingFaceRealtimeHandler
        logger.info("Using HuggingFace Realtime backend")
        return HuggingFaceRealtimeHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    elif backend == "gemini":
        from reachy_mini_conversation_app.gemini_live import GeminiLiveHandler
        logger.info("Using Gemini Live backend")
        return GeminiLiveHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    else:
        # Default to OpenAI
        from reachy_mini_conversation_app.openai_realtime import OpenaiRealtimeHandler
        logger.info("Using OpenAI Realtime backend")
        return OpenaiRealtimeHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)


# ============================================================
# Dynamic handler class selection for conv_inject
# ============================================================

def get_handler_module_class() -> tuple[str, str]:
    """
    Returns (module_name, class_name) based on CONVERSATION_BACKEND.
    Used by conv_inject.py to know which realtime handler classes to wrap.
    """
    backend = os.getenv("CONVERSATION_BACKEND", "openai").lower().strip()

    if backend == "huggingface":
        return (
            "reachy_subconscious_expression_app.conversation.huggingface_realtime",
            "HuggingFaceRealtimeHandler",
        )
    elif backend == "gemini":
        return (
            "reachy_mini_conversation_app.gemini_live",
            "GeminiLiveHandler",
        )
    else:
        # Default to OpenAI
        return (
            "reachy_mini_conversation_app.openai_realtime",
            "OpenaiRealtimeHandler",
        )
