"""M32 — Haystack-backed semantic search over HA entities.

The LLM often gets asked things like "turn on the kitchen light" but doesn't
know the exact entity_id (`light.kitchen_ceiling_main_1`). Without RAG over
the live entity list, the LLM has to either guess or call get_states with no
filter (returning 600+ entities — overflows context).

This module fetches the entity list once on demand, builds an in-memory
BM25 index over both entity_id and friendly_name, and exposes a search
function the new `home_assistant_find_entity` tool wraps.

BM25 only — no embedding model needed, no extra disk for transformers.
"""

from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Any

from haystack import Document
from haystack.components.retrievers.in_memory import InMemoryBM25Retriever
from haystack.document_stores.in_memory import InMemoryDocumentStore


log = logging.getLogger("entity_search")

# Re-fetch entities at most every TTL_S seconds; older queries hit the cache.
TTL_S = 60.0


@dataclass
class EntityHit:
    entity_id: str
    friendly_name: str
    state: str
    score: float


class EntityIndex:
    """In-memory BM25 index over HA entities. Thread-safe; lazy-builds the
    store on first query and refreshes every TTL_S seconds."""

    def __init__(self, ttl_s: float = TTL_S):
        self._ttl_s = ttl_s
        self._lock = threading.Lock()
        self._store: InMemoryDocumentStore | None = None
        self._retriever: InMemoryBM25Retriever | None = None
        self._built_at: float = 0.0
        self._entity_count: int = 0

    def _entities_to_documents(self, entities: list[dict]) -> list[Document]:
        """Build BM25-indexable documents.

        Weighting strategy: friendly_name appears twice (it's the human-given
        label, more likely to match user phrasing), entity_id appears once
        but with separators replaced so its tokens are searchable.
        """
        docs: list[Document] = []
        for e in entities:
            eid = e.get("entity_id", "")
            if not eid:
                continue
            attrs = e.get("attributes", {}) or {}
            friendly = attrs.get("friendly_name") or eid
            eid_tokens = eid.replace(".", " ").replace("_", " ")
            content = f"{friendly}. {friendly}. {eid_tokens}"
            docs.append(Document(
                content=content,
                meta={
                    "entity_id": eid,
                    "friendly_name": friendly,
                    "state": e.get("state", ""),
                    "domain": eid.split(".", 1)[0] if "." in eid else "",
                },
            ))
        return docs

    def rebuild(self, entities: list[dict]) -> int:
        """Replace the index contents with `entities`. Returns count."""
        with self._lock:
            store = InMemoryDocumentStore()
            docs = self._entities_to_documents(entities)
            if docs:
                store.write_documents(docs)
            self._store = store
            self._retriever = InMemoryBM25Retriever(document_store=store)
            self._built_at = time.monotonic()
            self._entity_count = len(docs)
            log.info("entity index rebuilt with %d entities", len(docs))
            return len(docs)

    def stale(self) -> bool:
        return (
            self._store is None
            or (time.monotonic() - self._built_at) > self._ttl_s
        )

    def search(self, query: str, top_k: int = 5,
               domain: str | None = None) -> list[EntityHit]:
        """Return the top_k BM25 hits for `query`. Optionally constrain to a
        domain (e.g. "light", "switch"). Returns empty list if the index
        hasn't been built (caller should call rebuild() first)."""
        if self._retriever is None:
            return []
        with self._lock:
            kwargs: dict[str, Any] = {"query": query, "top_k": top_k}
            # Haystack 2.x InMemoryBM25Retriever uses `filters` for metadata constraints
            if domain:
                kwargs["filters"] = {"field": "meta.domain", "operator": "==",
                                     "value": domain}
            result = self._retriever.run(**kwargs)
        hits: list[EntityHit] = []
        for doc in (result.get("documents") or [])[:top_k]:
            meta = doc.meta or {}
            hits.append(EntityHit(
                entity_id=meta.get("entity_id", ""),
                friendly_name=meta.get("friendly_name", ""),
                state=meta.get("state", ""),
                score=float(doc.score or 0.0),
            ))
        return hits

    @property
    def entity_count(self) -> int:
        return self._entity_count


# Module-level singleton (one shared index across the process).
_DEFAULT: EntityIndex | None = None


def default_index() -> EntityIndex:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = EntityIndex()
    return _DEFAULT


def search_entities(query: str, *, top_k: int = 5, domain: str | None = None,
                    fetch_if_stale: bool = True) -> list[EntityHit]:
    """Convenience: search the default index, refreshing from HA if stale."""
    idx = default_index()
    if fetch_if_stale and idx.stale():
        from ..integrations.ha_client import ha_get
        rsp = ha_get("/api/states")
        if rsp.get("ok") and isinstance(rsp.get("data"), list):
            idx.rebuild(rsp["data"])
    return idx.search(query, top_k=top_k, domain=domain)
