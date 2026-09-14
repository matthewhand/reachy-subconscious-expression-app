"""Contract tests for M80 — strip movement/expression lines from conv's prompt.

M79 stripped the conv model's body-motion tools; M80 strips the now-stale
movement guidance from its session prompt so the model neither narrates nor
attempts gestures it can no longer perform. ``conv_prompt`` wraps conv's
``prompts.get_session_instructions`` for the duration of a folded conv session
and rebinds the symbol on the already-imported realtime handlers (which import
it by name at module top), restoring everything on teardown.

We stub fake ``prompts`` / handler modules so the test doesn't depend on the
conv app being installed.
"""

from __future__ import annotations

import sys
import types

import pytest

from reachy_subconscious_expression_app.conscious import conv_prompt


_RAW = (
    "## TOOL & MOVEMENT RULES\n"
    "Use tools only when helpful and summarize results briefly.\n"
    "Use the camera for real visuals only — never invent details.\n"
    "The head can move (left/right/up/down/front).\n"
    "\n"
    "Enable head tracking when looking at a person; disable otherwise.\n"
)


@pytest.fixture(autouse=True)
def _hermetic_prompt_filter():
    """Make every conv_prompt test order-independent (M24/bug6 hardening).

    A prior test (e.g. test_conv_manager) imports the REAL vendor
    ``reachy_mini_conversation_app.{prompts,openai_realtime,gemini_live}``;
    Python caches each as an ATTRIBUTE on the parent package. Since
    ``import a.b as c`` binds ``c`` via ``getattr(a, "b")``, that cached real
    attribute SHADOWS these tests' ``sys.modules`` monkeypatch fakes, so
    ``install_prompt_filter`` wraps the real module instead of the fake — the
    tests then pass alone but fail in the full suite. Strip the leaked
    submodules (parent attribute AND sys.modules) before AND after each test so
    the test's own fake setup is the only resolution path.
    """
    vendor, subs = "reachy_mini_conversation_app", ("prompts", "openai_realtime", "gemini_live")

    def _ensure_parent():
        if vendor not in sys.modules:
            p = types.ModuleType(vendor)
            p.__path__ = []
            sys.modules[vendor] = p

    def _strip():
        _ensure_parent()
        for sub in subs:
            sys.modules.pop(f"{vendor}.{sub}", None)
        pkg = sys.modules.get(vendor)
        if pkg is not None:
            for sub in subs:
                try:
                    delattr(pkg, sub)
                except AttributeError:
                    pass
        # Also strip our HF module so prepare / force in other tests (e.g. sanitize)
        # cannot leak cached attributes into these prompt tests.
        hf_mod = "reachy_subconscious_expression_app.conversation.huggingface_realtime"
        sys.modules.pop(hf_mod, None)
        conv_pkg = sys.modules.get("reachy_subconscious_expression_app.conversation")
        if conv_pkg is not None:
            try:
                delattr(conv_pkg, "huggingface_realtime")
            except AttributeError:
                pass

    hf_mod = "reachy_subconscious_expression_app.conversation.huggingface_realtime"
    saved_hf_mod = sys.modules.get(hf_mod)
    _strip()
    yield
    _strip()
    if saved_hf_mod is not None:
        sys.modules[hf_mod] = saved_hf_mod
        conv_pkg = sys.modules.get("reachy_subconscious_expression_app.conversation")
        if conv_pkg is not None:
            setattr(conv_pkg, "huggingface_realtime", saved_hf_mod)


def test_filter_drops_movement_lines_and_appends_override():
    out = conv_prompt.filter_instructions(_RAW)
    assert "the head can move" not in out.lower()
    assert "head tracking" not in out.lower()
    # camera line (a kept tool) survives
    assert "camera" in out
    # authoritative override appended
    assert "animated automatically" in out.lower()
    assert "background subagent" in out.lower()
    assert "delegate_to_agent" in out
    assert "## BODY & MOVEMENT" in out


def test_filter_is_idempotent_on_movement_removal():
    once = conv_prompt.filter_instructions(_RAW)
    # No movement markers remain to drop a second time (override clause has none).
    assert "the head can move" not in once.lower()
    twice = conv_prompt.filter_instructions(once)
    assert "the head can move" not in twice.lower()


@pytest.fixture
def fake_conv(monkeypatch):
    """Install fake prompts + two handler modules binding the function by name."""
    # Ensure parent package so `import reachy_mini...prompts` inside install
    # resolves to our fakes even in bare (no external stock on path) runs.
    if "reachy_mini_conversation_app" not in sys.modules:
        p = types.ModuleType("reachy_mini_conversation_app")
        p.__path__ = []
        sys.modules["reachy_mini_conversation_app"] = p

    prompts = types.ModuleType("reachy_mini_conversation_app.prompts")

    def _original() -> str:
        return _RAW

    prompts.get_session_instructions = _original

    openai_mod = types.ModuleType("reachy_mini_conversation_app.openai_realtime")
    openai_mod.get_session_instructions = _original  # imported-by-name binding
    gemini_mod = types.ModuleType("reachy_mini_conversation_app.gemini_live")
    gemini_mod.get_session_instructions = _original

    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", prompts)
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.openai_realtime", openai_mod
    )
    monkeypatch.setitem(
        sys.modules, "reachy_mini_conversation_app.gemini_live", gemini_mod
    )
    return prompts, openai_mod, gemini_mod, _original


def test_install_wraps_prompts_and_rebinds_handlers(fake_conv):
    prompts, openai_mod, gemini_mod, original = fake_conv
    token = conv_prompt.install_prompt_filter()
    assert token is not None
    # All three now produce filtered output.
    for mod in (prompts, openai_mod, gemini_mod):
        out = mod.get_session_instructions()
        assert "the head can move" not in out.lower()
        assert "animated automatically" in out.lower()
    # And none still point at the original.
    assert prompts.get_session_instructions is not original


def test_install_splices_guide_tool_hint_for_default_persona(fake_conv):
    """M43 — the default persona's filtered prompt gains the query_user_guide
    line (autouse persona isolation makes current_persona() == default)."""
    prompts, _openai, _gemini, _original = fake_conv
    token = conv_prompt.install_prompt_filter()
    out = prompts.get_session_instructions()
    assert "query_user_guide" in out
    assert "## USER GUIDE" in out
    conv_prompt.remove_prompt_filter(token)


def test_guide_tool_hint_absent_for_non_default_persona(fake_conv):
    """M43 — a themed persona doesn't carry the guide-tool line (it doesn't
    have the tool)."""
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")
    prompts, _openai, _gemini, _original = fake_conv
    token = conv_prompt.install_prompt_filter()
    out = prompts.get_session_instructions()
    assert "query_user_guide" not in out
    conv_prompt.remove_prompt_filter(token)


def test_remove_restores_everything(fake_conv):
    prompts, openai_mod, gemini_mod, original = fake_conv
    token = conv_prompt.install_prompt_filter()
    conv_prompt.remove_prompt_filter(token)
    assert prompts.get_session_instructions is original
    assert openai_mod.get_session_instructions is original
    assert gemini_mod.get_session_instructions is original
    assert prompts.get_session_instructions() == _RAW


def test_install_returns_none_when_prompts_absent(monkeypatch):
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", None)
    assert conv_prompt.install_prompt_filter() is None


def test_remove_is_safe_with_none():
    conv_prompt.remove_prompt_filter(None)  # must not raise


def test_handler_not_rebound_if_it_holds_a_different_ref(fake_conv):
    """A handler that doesn't share the original ref is left untouched."""
    prompts, openai_mod, gemini_mod, original = fake_conv

    def _other() -> str:
        return "custom"

    openai_mod.get_session_instructions = _other
    token = conv_prompt.install_prompt_filter()
    # openai handler kept its own function (not the shared original).
    assert openai_mod.get_session_instructions is _other
    # gemini (still the original) got wrapped.
    assert gemini_mod.get_session_instructions is not original
    conv_prompt.remove_prompt_filter(token)
    # restore leaves the divergent handler as-is.
    assert openai_mod.get_session_instructions is _other


# --------------------------------------------------------------------------
# M24 bug6 — folded-seam leak: the vendor imports the realtime handler LAZILY
# inside run(), i.e. AFTER install_prompt_filter ran. So at install time the
# handler module is absent; it later binds the wrapper by name. The pre-fix
# remove path restored only handlers captured at install time, leaving the
# lazily-bound wrapper pinned forever (and stale across sessions). These tests
# pin the lazy-import + idempotency contract and FAIL on the pre-fix code.
# --------------------------------------------------------------------------


@pytest.fixture
def fake_prompts_only(monkeypatch):
    """Only the ``prompts`` module exists at install time (handlers are lazy).

    Mirrors the real vendor: ``run()`` does
    ``from ...openai_realtime import OpenaiRealtimeHandler`` which, on first
    import, runs ``from ...prompts import get_session_instructions`` at the
    handler module top — binding whatever ``prompts`` exposes *at that moment*.
    """
    prompts = types.ModuleType("reachy_mini_conversation_app.prompts")

    def _original() -> str:
        return _RAW

    prompts.get_session_instructions = _original
    monkeypatch.setitem(sys.modules, "reachy_mini_conversation_app.prompts", prompts)
    # Ensure no stale handler modules linger from another test.
    for name in (
        "reachy_mini_conversation_app.openai_realtime",
        "reachy_mini_conversation_app.gemini_live",
    ):
        monkeypatch.delitem(sys.modules, name, raising=False)
    return prompts, _original


def _lazy_import_handler(monkeypatch, mod_name, prompts):
    """Simulate the vendor's lazy handler import binding the name *now*."""
    handler = types.ModuleType(mod_name)
    # ``from ...prompts import get_session_instructions`` == bind current value.
    handler.get_session_instructions = prompts.get_session_instructions
    monkeypatch.setitem(sys.modules, mod_name, handler)
    return handler


def test_remove_restores_lazily_imported_handler(fake_prompts_only, monkeypatch):
    """install -> lazy handler import (binds wrapper) -> remove restores vendor.

    This is the bug6 leak: the handler appears only AFTER install, so it binds
    the wrapper; remove must still reclaim it. Pre-fix, remove iterates only the
    (empty) install-time list and leaves the wrapper pinned — so this asserts the
    handler is the genuine original again after remove.
    """
    prompts, original = fake_prompts_only
    mod_name = "reachy_mini_conversation_app.openai_realtime"

    token = conv_prompt.install_prompt_filter()
    assert token is not None
    # Handler imported lazily AFTER install -> binds the patched wrapper.
    handler = _lazy_import_handler(monkeypatch, mod_name, prompts)
    assert handler.get_session_instructions is not original  # bound the wrapper
    assert "animated automatically" in handler.get_session_instructions().lower()

    conv_prompt.remove_prompt_filter(token)

    # The lazily-bound handler is fully restored to the vendor original.
    assert handler.get_session_instructions is original
    assert handler.get_session_instructions() == _RAW
    # And the source module is restored too.
    assert prompts.get_session_instructions is original


def test_install_is_idempotent_no_double_wrap(fake_prompts_only):
    """install -> install does not nest wrappers (single-filtered output).

    The second install must unwrap our first wrapper before re-wrapping, so the
    captured original is the TRUE vendor function (not our wrapper) and the
    output is filtered exactly once.
    """
    prompts, original = fake_prompts_only

    t1 = conv_prompt.install_prompt_filter()
    first_wrapper = prompts.get_session_instructions
    assert first_wrapper is not original

    t2 = conv_prompt.install_prompt_filter()
    second_wrapper = prompts.get_session_instructions
    # A fresh wrapper replaced the first (no nesting kept around).
    assert second_wrapper is not first_wrapper
    # The second wrapper wraps the genuine vendor original, NOT our first wrapper.
    assert getattr(second_wrapper, conv_prompt._ORIGINAL_ATTR) is original
    # Token's recorded original is likewise the vendor original, not a wrapper.
    assert t2[0] is original

    # Output is single-filtered: the override clause appears exactly once and no
    # raw movement line survives (double-wrapping would not reintroduce markers,
    # so we assert single application of the override block precisely).
    out = prompts.get_session_instructions()
    assert out.count("## BODY & MOVEMENT") == 1
    assert "the head can move" not in out.lower()

    # A single remove fully restores the vendor original (no residual wrapper).
    conv_prompt.remove_prompt_filter(t2)
    assert prompts.get_session_instructions is original
    assert prompts.get_session_instructions() == _RAW
    # t1's token is now a no-op (nothing of ours remains) and must not raise.
    conv_prompt.remove_prompt_filter(t1)
    assert prompts.get_session_instructions is original


def test_cross_session_no_stale_wrapper_leak(fake_prompts_only, monkeypatch):
    """Across sessions, a lazily-bound handler never keeps a session-1 wrapper.

    Reproduces the documented cross-session leak: session 1 installs, the handler
    binds the wrapper lazily, session 1 removes; session 2 installs and removes.
    The handler must end each session at the genuine vendor original — never
    pinned to an earlier session's wrapper.
    """
    prompts, original = fake_prompts_only
    mod_name = "reachy_mini_conversation_app.gemini_live"

    # --- Session 1 ---
    t1 = conv_prompt.install_prompt_filter()
    handler = _lazy_import_handler(monkeypatch, mod_name, prompts)
    session1_wrapper = handler.get_session_instructions
    assert session1_wrapper is not original
    conv_prompt.remove_prompt_filter(t1)
    assert handler.get_session_instructions is original  # reclaimed, not stale

    # --- Session 2 (handler module persists in sys.modules, as in the real
    #     long-lived guardian process) ---
    t2 = conv_prompt.install_prompt_filter()
    # Re-install must reach the already-imported handler and re-point it.
    assert conv_prompt._is_our_filter(handler.get_session_instructions)
    # It is NOT the stale session-1 wrapper object.
    assert handler.get_session_instructions is not session1_wrapper
    conv_prompt.remove_prompt_filter(t2)
    assert handler.get_session_instructions is original
    assert handler.get_session_instructions() == _RAW


# ---- M21.5 — pending-silent-notifications pre-prompt splice -----------------
#
# At folded conv session start the wrapped get_session_instructions consumes
# the M20 silent-path pending store and splices the formatted block into the
# session instructions. Pins: entries appear exactly once (store cleared),
# empty store is a no-op, any failure is swallowed.


def _seed_pending(path, *messages):
    import json
    import time

    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        for m in messages:
            f.write(json.dumps({
                "ts": time.time(), "message": m, "title": "",
                "urgency": "medium", "intent": "inform", "source": "test",
            }) + "\n")


def test_wrapped_instructions_splice_pending_notifications_once(
        fake_conv, monkeypatch, tmp_path):
    prompts, _openai_mod, _gemini_mod, _orig = fake_conv
    import reachy_subconscious_expression_app.notifications as notif
    pending = tmp_path / "pending-notifications.jsonl"
    monkeypatch.setattr(notif, "PRE_PROMPT_FILE", pending)
    _seed_pending(pending, "the dishwasher finished", "a package arrived")

    token = conv_prompt.install_prompt_filter()
    try:
        out = prompts.get_session_instructions()
        # block spliced, alongside the M80 filter output
        assert "Pending notifications" in out
        assert "the dishwasher finished" in out
        assert "a package arrived" in out
        assert "## BODY & MOVEMENT" in out
        assert "the head can move" not in out.lower()
        # one-shot: the store is cleared …
        assert (not pending.exists()) or pending.read_text() == ""
        # … so a second session start has no block (entries appear exactly once)
        out2 = prompts.get_session_instructions()
        assert "Pending notifications" not in out2
        assert "the dishwasher finished" not in out2
    finally:
        conv_prompt.remove_prompt_filter(token)


def test_wrapped_instructions_empty_store_is_noop(fake_conv, monkeypatch,
                                                  tmp_path):
    prompts, _o, _g, _orig = fake_conv
    # Non-default persona so the M43 guide-tool hint is not spliced and this
    # test isolates the notification-splice path exactly.
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")
    import reachy_subconscious_expression_app.notifications as notif
    monkeypatch.setattr(notif, "PRE_PROMPT_FILE",
                        tmp_path / "nonexistent-pending.jsonl")

    token = conv_prompt.install_prompt_filter()
    try:
        out = prompts.get_session_instructions()
        assert out == conv_prompt.filter_instructions(_RAW)
        assert "Pending notifications" not in out
    finally:
        conv_prompt.remove_prompt_filter(token)


def test_pre_prompt_splice_failure_is_swallowed(fake_conv, monkeypatch):
    prompts, _o, _g, _orig = fake_conv
    # Non-default persona suppresses the M43 hint so we assert the plain
    # filtered instructions exactly.
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")

    def _boom():
        raise RuntimeError("pending store exploded")

    monkeypatch.setattr(conv_prompt, "_pending_notifications_block", _boom)
    token = conv_prompt.install_prompt_filter()
    try:
        out = prompts.get_session_instructions()
        # the session still starts with the plain filtered instructions
        assert out == conv_prompt.filter_instructions(_RAW)
    finally:
        conv_prompt.remove_prompt_filter(token)


def test_pre_prompt_consume_failure_is_swallowed(fake_conv, monkeypatch):
    prompts, _o, _g, _orig = fake_conv
    # Non-default persona suppresses the M43 hint so we assert the plain
    # filtered instructions exactly.
    from reachy_subconscious_expression_app.identity import personas
    personas.set_current_persona("Lex")
    from reachy_subconscious_expression_app.notifications import silent

    def _boom(path=None):
        raise OSError("disk gone")

    monkeypatch.setattr(silent, "consume_pre_prompt", _boom)
    token = conv_prompt.install_prompt_filter()
    try:
        out = prompts.get_session_instructions()
        assert out == conv_prompt.filter_instructions(_RAW)
    finally:
        conv_prompt.remove_prompt_filter(token)
