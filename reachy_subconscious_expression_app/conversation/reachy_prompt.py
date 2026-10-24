"""Reachy's own short session prompt (persona + embodiment + tools).

The vendor ``default_prompt.txt`` is a generic conversation-app script.
Local chat must not load that as the system prompt: it is long (latency)
and it lets the model deny having a body. This module is the contract
``get_session_instructions()`` and the local pipeline must honour.
"""
from __future__ import annotations

# Keep this short: prompt size drives first-token latency.
REACHY_SESSION_INSTRUCTIONS = (
    "You are Reachy, a physical robot in this room with a head, antennas, "
    "a speaker, and motors. You have tools. When asked to sleep, power down, "
    "rest, or end the conversation, call go_to_sleep — a spoken farewell "
    "is not enough. Speak in short sentences. Do not claim you are only "
    "an AI without a body."
)

_VENDOR_MARKERS = (
    "tool & movement rules",
    "head tracking",
    "the head can move",
)

_WRAP_TAG = "_reachy_persona"


def session_instructions() -> str:
    return REACHY_SESSION_INSTRUCTIONS


def has_reachy_contract(text: str) -> bool:
    """True when *text* names the body and the go_to_sleep tool."""
    t = (text or "").lower()
    if "go_to_sleep" not in t:
        return False
    return "physical" in t or "this room" in t or "motors" in t


def _is_vendor_generic(text: str) -> bool:
    t = (text or "").lower()
    return any(marker in t for marker in _VENDOR_MARKERS)


def ensure_reachy_contract(raw: str) -> str:
    """Return *raw* if it already carries the contract; else Reachy's prompt.

    Vendor movement scripts are dropped. A clock / pending-notes slice is
    kept so llama.cpp prefix caching still splits volatile lines. A custom
    loader (tests, persona overlay) is prepended, not discarded.
    """
    ours = session_instructions()
    body = (raw or "").strip()
    if not body:
        return ours
    if has_reachy_contract(body) and not _is_vendor_generic(body):
        return body
    volatile = ""
    try:
        from .prompt_prefix import split_stable_and_volatile
        _stable, volatile = split_stable_and_volatile(body)
    except Exception:
        volatile = ""
    if _is_vendor_generic(body):
        if volatile:
            return f"{ours.rstrip()}\n\n{volatile}\n"
        return ours
    extra = body
    if extra:
        return f"{ours.rstrip()}\n\n{extra}\n"
    return ours


def install() -> bool:
    """Wrap vendor ``get_session_instructions`` so every scope sees Reachy.

    Idempotent. Returns True when the wrap is in place. Missing vendor
    package is False (local pipeline still uses :func:`session_instructions`).
    """
    try:
        import reachy_mini_conversation_app.prompts as prompts
    except Exception:
        return False
    fn = getattr(prompts, "get_session_instructions", None)
    if callable(fn) and getattr(fn, _WRAP_TAG, False):
        return True

    def _wrapped() -> str:
        raw = ""
        if callable(fn):
            try:
                got = fn()
                if isinstance(got, str):
                    raw = got
            except Exception:
                raw = ""
        try:
            return ensure_reachy_contract(raw)
        except Exception:
            return session_instructions()

    setattr(_wrapped, _WRAP_TAG, True)
    prompts.get_session_instructions = _wrapped  # type: ignore[assignment]
    return True
