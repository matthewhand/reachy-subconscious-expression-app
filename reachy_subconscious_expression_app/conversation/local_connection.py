"""Duck-typed realtime connection adapter for ``conv_inject`` support."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .local_pipeline import LocalPipelineHandler


class _LocalConnectionItem:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self._handler = handler

    async def create(self, **kwargs: Any) -> None:
        item = kwargs.get("item", {})
        content = item.get("content", [])
        text = ""
        if isinstance(content, list):
            for c in content:
                if isinstance(c, dict) and "text" in c:
                    text += c["text"]
                elif isinstance(c, str):
                    text += c
        elif isinstance(content, str):
            text = content
        role = item.get("role", "user")
        if text:
            await self._handler.inject_text(role, text)


class _LocalConnectionResponse:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self._handler = handler

    async def create(self, **kwargs: Any) -> None:
        # No-op since item.create triggers generation directly
        pass


class _LocalConnectionConversation:
    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self.item = _LocalConnectionItem(handler)


class _LocalConnection:
    """Duck-typed connection for conv_inject.py support."""

    def __init__(self, handler: "LocalPipelineHandler") -> None:
        self.conversation = _LocalConnectionConversation(handler)
        self.response = _LocalConnectionResponse(handler)
