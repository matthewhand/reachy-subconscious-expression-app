"""Issue #56 (C1): every ``VERB_*`` the code references must exist.

``VERB_RESET_HEAD`` and ``VERB_NUDGE`` were referenced by POST
/control/reset_head and the guardian dispatch chain but never defined in
``core.live_contracts``. The route returned 500 *after* moving the head, and
every verb that fell past ``VERB_CAPTURE`` in the dispatch chain raised
AttributeError. No test caught it for weeks, because tests only covered
each route on its own. This scan covers the whole package.
"""

from __future__ import annotations

import re
from pathlib import Path

import reachy_subconscious_expression_app as pkg
from reachy_subconscious_expression_app.core import live_contracts

PKG_ROOT = Path(pkg.__file__).resolve().parent
_REF = re.compile(r"\bVERB_[A-Z][A-Z0-9_]*\b")


def _referenced_verbs() -> dict[str, list[str]]:
    seen: dict[str, list[str]] = {}
    for py in PKG_ROOT.rglob("*.py"):
        text = py.read_text(encoding="utf-8", errors="replace")
        for m in _REF.finditer(text):
            seen.setdefault(m.group(0), []).append(
                str(py.relative_to(PKG_ROOT)))
    return seen


def test_every_referenced_verb_constant_is_defined():
    missing = {name: sorted(set(files))
               for name, files in _referenced_verbs().items()
               if not hasattr(live_contracts, name)}
    assert not missing, f"VERB_* referenced but not defined: {missing}"


def test_every_verb_constant_is_a_known_verb():
    consts = {n: getattr(live_contracts, n) for n in dir(live_contracts)
              if n.startswith("VERB_")}
    assert consts, "no VERB_* constants found"
    unknown = {n: v for n, v in consts.items()
               if v not in live_contracts.KNOWN_VERBS}
    assert not unknown, f"VERB_* not in KNOWN_VERBS: {unknown}"
    # Distinct wire tokens — two constants must never alias one verb.
    assert len(set(consts.values())) == len(consts)


def test_reset_head_and_nudge_tokens():
    assert live_contracts.VERB_RESET_HEAD == "reset_head"
    assert live_contracts.VERB_NUDGE == "nudge"


def test_guardian_dispatch_reaches_every_branch(monkeypatch):
    """Walk the guardian's if/elif dispatch with every known verb: none may
    raise AttributeError (the chain evaluates each ``live_contracts.VERB_*``
    up to the matching branch)."""
    from reachy_subconscious_expression_app.guardian import orchestrator as orch

    calls: list[str] = []

    class _Stub:
        def __getattr__(self, name):
            def _f(*a, **k):
                calls.append(name)
                return False
            return _f

    stub = _Stub()
    stub.wake_models = ["okay_nabu"]
    errors: list[str] = []

    def _exc(msg, *a, **k):
        errors.append(msg % a if a else msg)

    monkeypatch.setattr(orch.log, "exception", _exc)
    for verb in sorted(live_contracts.KNOWN_VERBS):
        orch.Guardian._handle_request_verb(stub, verb, "test", arg="")
    assert not errors, errors
    assert "_handle_reset_head_verb" in calls
    assert "_handle_nudge_verb" in calls
