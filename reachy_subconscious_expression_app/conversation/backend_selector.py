from __future__ import annotations

import os
import logging
from typing import Any, Optional

logger = logging.getLogger(__name__)


def get_realtime_handler(deps: Any, gradio_mode: bool = False, instance_path: Optional[str] = None):
    """
    Returns the appropriate realtime handler based on CONVERSATION_BACKEND env var.
    
    Supported backends:
    - "huggingface" (ONLY IMPLEMENTED BACKEND)
    - "openai" (NOT IMPLEMENTED - will raise NotImplementedError)
    - "gemini" (NOT IMPLEMENTED - will raise NotImplementedError)
    
    Default is "huggingface" since it's the only working backend.
    Set CONVERSATION_BACKEND=huggingface explicitly to avoid confusion.
    """
    backend = os.getenv("CONVERSATION_BACKEND", "huggingface").lower().strip()

    if backend == "huggingface":
        from .huggingface_realtime import HuggingFaceRealtimeHandler
        logger.info("Using HuggingFace Realtime backend")
        return HuggingFaceRealtimeHandler(deps, gradio_mode=gradio_mode, instance_path=instance_path)

    elif backend == "gemini":
        logger.error("CONVERSATION_BACKEND=gemini is not implemented. Use 'huggingface' instead.")
        raise NotImplementedError(
            "Gemini Live backend is not implemented. "
            "Only 'huggingface' backend is currently supported. "
            "Set CONVERSATION_BACKEND=huggingface in your .env file."
        )

    elif backend == "openai":
        logger.error("CONVERSATION_BACKEND=openai is not implemented. Use 'huggingface' instead.")
        raise NotImplementedError(
            "OpenAI Realtime backend is not implemented. "
            "Only 'huggingface' backend is currently supported. "
            "Set CONVERSATION_BACKEND=huggingface in your .env file."
        )

    else:
        logger.error("Unknown CONVERSATION_BACKEND=%s. Use 'huggingface'.", backend)
        raise ValueError(
            f"Unknown CONVERSATION_BACKEND={backend!r}. "
            "Only 'huggingface' is supported. "
            "Set CONVERSATION_BACKEND=huggingface in your .env file."
        )


# ============================================================
# Dynamic handler class selection for conv_inject
# ============================================================

def get_handler_module_class() -> tuple[str, str]:
    """
    Returns (module_name, class_name) based on CONVERSATION_BACKEND.
    Used by conv_inject.py to know which realtime handler classes to wrap.
    
    Only "huggingface" backend is implemented. Other backends will raise errors.
    """
    backend = os.getenv("CONVERSATION_BACKEND", "huggingface").lower().strip()

    if backend == "huggingface":
        return (
            "reachy_subconscious_expression_app.conversation.huggingface_realtime",
            "HuggingFaceRealtimeHandler",
        )
    elif backend == "gemini":
        raise NotImplementedError(
            "Gemini Live backend is not implemented. Use CONVERSATION_BACKEND=huggingface"
        )
    elif backend == "openai":
        raise NotImplementedError(
            "OpenAI Realtime backend is not implemented. Use CONVERSATION_BACKEND=huggingface"
        )
    else:
        raise ValueError(
            f"Unknown CONVERSATION_BACKEND={backend!r}. Use CONVERSATION_BACKEND=huggingface"
        )
