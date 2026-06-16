"""Give the conversation model a ``query_user_guide`` tool (M43).

The default persona (Nabu) is the robot's front desk: a brand-new user wakes
it and asks "what can you do?" or "how do I turn on guard mode?". The realtime
conv model can talk, but it knows nothing about *this* robot's features — wake
words, guard mode, the WebUI tabs, notification setup, the CLI tools. All of
that lives in the project's USER_GUIDE.md, which ships in the *docs* repo
(``~/reachy-boot``), not the app package. So without help the model either
guesses or makes something up.

M43 closes that gap with one new conv-side tool: ``query_user_guide(question)``.
Its handler searches the USER_GUIDE content **on-device** with an in-memory
BM25 index (the exact Haystack pattern :mod:`entity_search` already uses for HA
entities — no embedding model, no network) and returns the best-matching
section(s) as concise text the model relays in its own voice. So "how do I turn
on guard mode?" surfaces the guide's guard-mode section, and the model answers
truthfully from the robot's real documentation.

**Sourcing the guide (design choice (a) — read, don't fork).** The guide is
read at first tool use from a configurable path (``REACHY_USER_GUIDE_PATH``,
default ``~/reachy-boot/USER_GUIDE.md``). We deliberately do NOT ship a packaged
snapshot under the app: that would fork a 1300-line document and let the
shipped copy rot against the canonical one in the docs repo. Reading the live
file keeps a single source of truth. The cost is that the file may be absent
(docs repo not checked out) — so the tool **degrades gracefully**: a missing or
unreadable guide makes the tool answer ``{"status": "unavailable", …}`` rather
than raise, exactly like the read-only introspection tool's "unknown" blocks.

The index is built **lazily** on first query and cached for the process
(refreshed only if the file's mtime changes), in-memory, BM25.

Installed at the same loose seam as M79's tool *strip* and M81's ``go_to_sleep``
*inject*: we add the tool to conv's two registry globals for the session and
restore them after — never editing the vendor package.

  * ``ALL_TOOLS`` — what ``_dispatch_tool_call`` looks up to execute.
  * ``ALL_TOOL_SPECS`` — what ``get_tool_specs()`` advertises to the model.

**Default-persona gating.** This tool is the *default* persona's concierge
behaviour: Nabu ("the calm, helpful, professional default") is the one users
meet first and ask "what can you do?". The themed personas (Lex's banter,
Boris's monster act, …) are not feature-guides and shouldn't carry the tool or
the prompt line. So :func:`install_guide_tool` is gated ON for the default
persona only (overridable via ``REACHY_GUIDE_TOOL_ALL_PERSONAS=1`` for testing
or operator preference); for any other persona it's a no-op that returns
``None``.

The tool subclasses nothing from conv (it only needs an async ``__call__`` and
a ``spec()``), so this module imports cleanly without the conv app installed
and is unit-testable against a fake ``core_tools`` and a fixture guide file.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("conscious.conv_guide")

GUIDE_TOOL_NAME = "query_user_guide"

# Default location of the canonical user guide (docs repo, READ-ONLY for us).
# Resolved live via _guide_path() on every (re)build so an env override set
# after import is honoured — same idiom as live_contracts._resolve().
GUIDE_PATH_DEFAULT = Path.home() / "reachy-boot" / "USER_GUIDE.md"

# How many guide sections the tool returns by default.
DEFAULT_TOP_K = 3

# Cap on how much of each returned section we hand back, so a single huge
# section can't blow the model's context. Sections are usually well under this.
_MAX_SECTION_CHARS = 1400

_DESCRIPTION = (
    "Search this robot's own user guide and return the most relevant "
    "section(s). Call this whenever the user asks what you can do, what your "
    "features are, or how to use, set up, enable, configure, or troubleshoot "
    "something about this robot — for example 'what can you do?', 'how do I "
    "turn on guard mode?', 'how do I change your voice?', 'how do I set up "
    "notifications?'. The returned text is from the real documentation; read "
    "it and answer the user in your own words. If the guide is unavailable, "
    "say you can't look it up right now."
)

_PARAMETERS_SCHEMA: Dict[str, Any] = {
    "type": "object",
    "properties": {
        "question": {
            "type": "string",
            "description": (
                "What the user wants to know about the robot, in their own "
                "words, e.g. 'how do I turn on guard mode?'."
            ),
        }
    },
    "required": ["question"],
}


def _guide_path() -> Path:
    """Resolve the guide path, honoring ``REACHY_USER_GUIDE_PATH`` on each call.

    Mirrors ``live_contracts._resolve`` / ``personas.current_persona_file`` —
    the override is read live (not frozen at import) so tests and operators can
    redirect it regardless of import order. ``~`` in the override is expanded.
    """
    override = os.environ.get("REACHY_USER_GUIDE_PATH")
    if override:
        return Path(override).expanduser()
    return GUIDE_PATH_DEFAULT


# Split the guide into sections at any markdown heading (#, ##, ###, …). Each
# section runs from one heading up to (not including) the next, so a retrieved
# document carries its heading as the title plus the prose under it.
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*\S)\s*$")

# Pure-scaffold sections to exclude from the index: a table of contents is just
# a link list of every other heading, so it shares vocabulary with EVERY query
# and crowds out the real content section the user wants (observed: "how do I
# change your voice?" matched the TOC over the actual TTS section). Matched on
# the lower-cased, stripped heading text.
_SKIP_TITLES = frozenset({"table of contents", "contents"})


def split_into_sections(markdown: str) -> List[Dict[str, str]]:
    """Split ``markdown`` into heading-delimited sections.

    Returns a list of ``{"title": <heading text>, "body": <full chunk>}``.
    The ``body`` includes the heading line itself so the model sees the section
    name. Content before the first heading (a preamble, if any) is dropped — it
    has no title to retrieve on and the guide always opens with one. Pure
    function (no I/O): trivially unit-testable.
    """
    sections: List[Dict[str, str]] = []
    cur_title: Optional[str] = None
    cur_lines: List[str] = []

    def _flush() -> None:
        if cur_title is None:
            return
        body = "\n".join(cur_lines).strip()
        sections.append({"title": cur_title, "body": body})

    for line in markdown.split("\n"):
        m = _HEADING_RE.match(line)
        if m:
            _flush()
            cur_title = m.group(2).strip()
            cur_lines = [line]
        elif cur_title is not None:
            cur_lines.append(line)
    _flush()
    return sections


class GuideIndex:
    """In-memory BM25 index over the user guide's sections.

    Thread-safe; lazy-builds on first query from the resolved guide path and
    rebuilds only when that file's mtime changes (so an edited guide is picked
    up without a restart, but a hot path doesn't re-tokenise 1300 lines every
    call). Reuses the Haystack ``InMemoryBM25Retriever`` pattern from
    :mod:`entity_search` — BM25 only, no embedding model, no network.

    Every public method is failure-tolerant: a missing/unreadable guide leaves
    the index empty and :meth:`available` ``False`` — it never raises.
    """

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._retriever: Any = None
        self._sections: List[Dict[str, str]] = []
        self._source_path: Optional[Path] = None
        self._source_mtime: Optional[float] = None

    # ---- build ------------------------------------------------------------

    def _read_guide(self) -> Optional[str]:
        """Read the resolved guide file, or ``None`` if absent/unreadable."""
        path = _guide_path()
        try:
            text = path.read_text(encoding="utf-8")
        except (FileNotFoundError, OSError, UnicodeDecodeError):
            log.debug("user guide not readable at %s", path, exc_info=True)
            self._source_path = path
            self._source_mtime = None
            return None
        self._source_path = path
        try:
            self._source_mtime = path.stat().st_mtime
        except OSError:
            self._source_mtime = None
        return text

    def _build_from_text(self, markdown: str) -> int:
        """Replace the index contents from ``markdown``. Returns section count."""
        from haystack import Document
        from haystack.components.retrievers.in_memory import (
            InMemoryBM25Retriever,
        )
        from haystack.document_stores.in_memory import InMemoryDocumentStore

        # Index every heading-delimited section except pure-scaffold ones
        # (table of contents) — see _SKIP_TITLES.
        sections = [
            s for s in split_into_sections(markdown)
            if s["title"].strip().lower() not in _SKIP_TITLES
        ]
        store = InMemoryDocumentStore()
        docs: List[Any] = []
        for sec in sections:
            # Weight the title: it's the human-facing section name most likely
            # to echo the user's phrasing ("guard mode", "wake words"), so it
            # appears twice — same trick entity_search uses for friendly_name.
            content = f"{sec['title']}. {sec['title']}.\n{sec['body']}"
            docs.append(Document(content=content, meta={
                "title": sec["title"],
                "body": sec["body"],
            }))
        if docs:
            store.write_documents(docs)
        self._sections = sections
        self._retriever = InMemoryBM25Retriever(document_store=store)
        log.info("user-guide index built: %d sections from %s",
                 len(sections), self._source_path)
        return len(sections)

    def _stale(self) -> bool:
        """True if the index needs a (re)build: never built, or the source file
        changed/appeared/disappeared since the last build."""
        if self._retriever is None:
            return True
        try:
            mtime = _guide_path().stat().st_mtime
        except OSError:
            mtime = None
        return mtime != self._source_mtime

    def ensure_built(self) -> bool:
        """Build the index if stale. Returns whether a usable index exists.

        Best-effort: any failure (missing file, Haystack error) leaves the
        index empty and returns ``False`` — never raises.
        """
        with self._lock:
            if not self._stale():
                return self._retriever is not None and bool(self._sections)
            text = self._read_guide()
            if text is None:
                self._retriever = None
                self._sections = []
                return False
            try:
                self._build_from_text(text)
            except Exception:
                log.exception("user-guide index build failed (non-fatal)")
                self._retriever = None
                self._sections = []
                return False
            return bool(self._sections)

    # ---- query ------------------------------------------------------------

    def available(self) -> bool:
        """Whether a usable guide index exists right now (builds if needed)."""
        return self.ensure_built()

    def search(self, question: str, top_k: int = DEFAULT_TOP_K
               ) -> List[Dict[str, str]]:
        """Return the top_k matching sections for ``question``.

        Each hit is ``{"title", "text", "score"}`` with ``text`` clipped to
        :data:`_MAX_SECTION_CHARS`. Returns ``[]`` if the guide is unavailable
        or the query is empty. Never raises.
        """
        question = (question or "").strip()
        if not question:
            return []
        if not self.ensure_built():
            return []
        try:
            with self._lock:
                result = self._retriever.run(query=question, top_k=top_k)
            docs = result.get("documents") or []
        except Exception:
            log.exception("user-guide search failed (non-fatal)")
            return []
        hits: List[Dict[str, str]] = []
        for doc in docs[:top_k]:
            meta = getattr(doc, "meta", None) or {}
            body = str(meta.get("body") or "")
            if len(body) > _MAX_SECTION_CHARS:
                body = body[:_MAX_SECTION_CHARS].rstrip() + " …"
            hits.append({
                "title": str(meta.get("title") or ""),
                "text": body,
                "score": round(float(getattr(doc, "score", 0.0) or 0.0), 4),
            })
        return hits

    @property
    def section_count(self) -> int:
        return len(self._sections)


# Module-level singleton (one shared index across the process), like
# entity_search.default_index().
_DEFAULT: Optional[GuideIndex] = None


def default_index() -> GuideIndex:
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = GuideIndex()
    return _DEFAULT


class QueryUserGuideTool:
    """A conv-compatible tool that searches the user guide on-device.

    Matches conv's ``Tool`` duck-type — an async ``__call__(deps, **kwargs)``
    returning a result dict, plus a ``spec()`` for the advertised tool list —
    without importing conv's abstract base, so this stays import-safe. The
    index is injectable for tests; the handler never raises into conv's tool
    dispatch — a missing guide degrades to ``status="unavailable"``.
    """

    name = GUIDE_TOOL_NAME
    description = _DESCRIPTION
    parameters_schema = _PARAMETERS_SCHEMA

    def __init__(self, index: Optional[GuideIndex] = None,
                 top_k: int = DEFAULT_TOP_K) -> None:
        self._index = index
        self._top_k = top_k

    def _idx(self) -> GuideIndex:
        return self._index if self._index is not None else default_index()

    def spec(self) -> Dict[str, Any]:
        """Realtime function spec — mirrors conv ``Tool.spec()`` shape."""
        return {
            "type": "function",
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters_schema,
        }

    async def __call__(self, deps: Any = None, **kwargs: Any) -> Dict[str, Any]:
        question = str(kwargs.get("question") or "").strip()
        if not question:
            return {
                "status": "error",
                "detail": "No question was provided to look up.",
            }
        try:
            idx = self._idx()
            if not idx.available():
                return {
                    "status": "unavailable",
                    "detail": (
                        "The user guide isn't available right now, so I can't "
                        "look that up. Tell the user you can't check the guide "
                        "at the moment."
                    ),
                }
            hits = idx.search(question, top_k=self._top_k)
        except Exception:
            log.exception("query_user_guide: search raised")
            return {
                "status": "error",
                "detail": "Could not search the user guide.",
            }
        if not hits:
            return {
                "status": "no_match",
                "detail": (
                    "Nothing in the user guide matched that. Answer from what "
                    "you know, or tell the user it isn't covered in the guide."
                ),
            }
        log.info("query_user_guide: %d section(s) for %r",
                 len(hits), question[:80])
        return {
            "status": "ok",
            "question": question,
            "sections": hits,
        }


def _gate_to_default_persona() -> bool:
    """Whether the guide tool should install for the current persona.

    ON only for the default persona (Nabu) — it's the concierge that meets new
    users and fields "what can you do?". ``REACHY_GUIDE_TOOL_ALL_PERSONAS=1``
    forces it on for every persona (operator/testing override). Best-effort: a
    failure resolving the persona defaults to installing (fail-open — losing
    the concierge silently is worse than carrying a harmless extra tool)."""
    flag = os.environ.get("REACHY_GUIDE_TOOL_ALL_PERSONAS", "").strip().lower()
    if flag in {"1", "true", "yes", "on"}:
        return True
    try:
        from ..identity.personas import current_persona, default_persona
        return current_persona().id == default_persona().id
    except Exception:
        log.debug("guide-tool persona gate: persona lookup failed; "
                  "installing anyway", exc_info=True)
        return True


def install_guide_tool(tool: QueryUserGuideTool | None = None):
    """Add the ``query_user_guide`` tool to conv's registry for this session.

    Gated to the default persona (see :func:`_gate_to_default_persona`): when
    the active persona is not the default, this is a no-op returning ``None``.

    Returns an opaque restore token (the saved registry globals) for
    :func:`remove_guide_tool`, or ``None`` if conv's tool module could not be
    imported or the persona gate said no (best-effort — must never block the
    conv loop).
    """
    if not _gate_to_default_persona():
        log.info("guide tool not installed — non-default persona")
        return None
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
    except Exception:
        log.debug("conv core_tools not importable — guide-tool install skipped",
                  exc_info=True)
        return None
    try:
        tool = tool or QueryUserGuideTool()
        saved_tools = dict(core.ALL_TOOLS)
        saved_specs = list(core.ALL_TOOL_SPECS)
        core.ALL_TOOLS = {**core.ALL_TOOLS, GUIDE_TOOL_NAME: tool}
        # Replace any stale spec of the same name, then append a fresh one.
        specs = [s for s in core.ALL_TOOL_SPECS if s.get("name") != GUIDE_TOOL_NAME]
        specs.append(tool.spec())
        core.ALL_TOOL_SPECS = specs
        log.info("installed conv query_user_guide tool; tools now: %s",
                 sorted(core.ALL_TOOLS))
        return (saved_tools, saved_specs)
    except Exception:
        log.exception("guide-tool install failed (non-fatal)")
        return None


def remove_guide_tool(token) -> None:
    """Restore conv's registry from an :func:`install_guide_tool` token.

    Safe with ``None``. Best-effort — failures are swallowed.
    """
    if token is None:
        return
    try:
        import reachy_mini_conversation_app.tools.core_tools as core
        saved_tools, saved_specs = token
        core.ALL_TOOLS = saved_tools
        core.ALL_TOOL_SPECS = saved_specs
        log.info("removed conv query_user_guide tool")
    except Exception:
        log.debug("guide-tool remove failed (non-fatal)", exc_info=True)
