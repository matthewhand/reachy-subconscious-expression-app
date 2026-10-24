"""M101 — guard vision IDLE-BACKFILL + BURST SUMMARIES.

Covers the whole milestone, ALL offline with the M99 endpoint fully MOCKED (a
fake client with ``is_configured`` / ``verify`` / ``summarise``; no real network,
no real camera, no secrets), over a tmp gallery:

  A) IDLE BACKFILL (guard.vision_backfill.run_idle_backfill)
     - candidate selection: analyzed-but-no-LLM-verdict (preliminary / negative
       / quiet-label partial) is a candidate; verified/disputed/not-yet-analyzed
       are NOT.
     - prioritisation: candidates nearest an existing LLM-verified frame go first.
     - budget: at most REACHY_VISION_BACKFILL_PER_IDLE deep passes per call.
     - annotation: each upgrade is written via gallery.annotate_consensus
       (preliminary -> verified/disputed).
     - no-op: unconfigured client / no candidates / budget 0 -> 0, no calls.
     - failure isolation: a verify() raise / read miss never stops the batch.

  B) BURST SUMMARIES (guard.vision_backfill.run_burst_summaries + grouping)
     - grouping: consecutive frames < threshold = one sequence; a >= threshold
       gap breaks it.
     - summary only when a sequence has a detection AND >= 2 frames AND no
       existing summary; stored + readable on the representative frame.
     - endpoint-gated; budgeted; idempotent (a summarised sequence is skipped).

  C) ORCHESTRATOR HOOK (Guardian._guard_idle_vision_pass)
     - fires run_idle_pass only when a configured client exists; no-op when the
       client is None / unconfigured / the gallery is None.
     - failure-isolated: an exception inside the pass never propagates.

The combined entry point ``run_idle_pass`` ties both halves together and is what
the orchestrator calls.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.guard import gallery as gal
from reachy_subconscious_expression_app.guard import vision_backfill as vbf
from reachy_subconscious_expression_app.guard.vision_llm import Verdict


# ---------------------------------------------------------------------------
# Fakes / fixtures
# ---------------------------------------------------------------------------


class FakeClient:
    """A stand-in for the M99 VisionLLMClient.

    ``is_configured`` is constructor-controlled. ``verify`` returns a queued /
    default Verdict and records each call's bytes. ``summarise`` returns a queued
    / default one-liner. Reusing one fake for both halves keeps the endpoint
    fully mocked — no httpx, no network, ever."""

    def __init__(self, *, configured=True, verdict=None, verdicts=None,
                 summary="a person walks past the door", raise_on_verify=False):
        self._configured = configured
        self._default_verdict = verdict if verdict is not None else Verdict(
            labels=["person"], description="a person")
        self._verdicts = list(verdicts) if verdicts is not None else None
        self._summary = summary
        self._raise = raise_on_verify
        self.verify_calls: list[bytes] = []
        self.summarise_calls: list[tuple[bytes, str]] = []

    def is_configured(self) -> bool:
        return self._configured

    def verify(self, jpeg: bytes):
        self.verify_calls.append(jpeg)
        if self._raise:
            raise RuntimeError("boom")
        if self._verdicts is not None:
            if not self._verdicts:
                return None
            return self._verdicts.pop(0)
        return self._default_verdict

    def summarise(self, jpeg: bytes, prompt: str) -> str:
        self.summarise_calls.append((jpeg, prompt))
        return self._summary


@pytest.fixture
def gallery(tmp_path):
    g = gal.GuardGallery(root=tmp_path / "gal", max_items=500, max_bytes=50_000_000)
    g.new_session(1000.0)
    return g


def _save(g, ts, jpeg=b"\xff\xd8\xfffr"):
    return g.save(jpeg, ts=ts, body_yaw=0.0, head_hint="level")


def _save_preliminary(g, ts, *, labels=("person",)):
    """A detector-hit frame with NO LLM verdict yet -> consensus preliminary."""
    eid = _save(g, ts)
    g.annotate_consensus(
        eid, yolo_detections=[{"label": l} for l in labels], llm_labels=None)
    return eid


def _save_negative(g, ts):
    """A fast-pass NEGATIVE: analyzed, no detection, no consensus."""
    eid = _save(g, ts)
    g.mark_analyzed(eid)
    return eid


def _save_verified(g, ts, *, labels=("person",)):
    """An already-LLM-verified frame (the deep pass agreed)."""
    eid = _save(g, ts)
    g.annotate_consensus(
        eid, yolo_detections=[{"label": l} for l in labels],
        llm_labels=list(labels), llm_description="confirmed")
    return eid


def _save_unanalyzed(g, ts):
    """A freshly captured frame the detector has NOT ruled on yet."""
    return _save(g, ts)


def _meta(g, eid):
    return json.loads((g.root / f"{eid}.json").read_text())


# ===========================================================================
# A) candidate selection (pure)
# ===========================================================================


def test_preliminary_partial_is_candidate():
    assert vbf.is_backfill_candidate(
        {"analyzed": True, "consensus": "preliminary",
         "detections": [{"label": "car"}]})


def test_negative_is_candidate():
    # analyzed, no detection, no consensus -> a fast-pass negative wants a pass.
    assert vbf.is_backfill_candidate({"analyzed": True, "detections": []})


def test_verified_is_not_candidate():
    assert not vbf.is_backfill_candidate(
        {"analyzed": True, "consensus": "verified",
         "detections": [{"label": "person"}]})


def test_disputed_is_not_candidate():
    assert not vbf.is_backfill_candidate(
        {"analyzed": True, "consensus": "disputed",
         "detections": [{"label": "person"}]})


def test_not_yet_analyzed_is_not_candidate():
    # A freshly saved frame (no flag, no consensus, empty detections) is still
    # in the live pipeline — backfill must leave its first verdict to the patrol.
    assert not vbf.is_backfill_candidate(
        {"analyzed": False, "detections": []})


def test_has_llm_verdict_only_for_verified_or_disputed():
    assert vbf.has_llm_verdict({"consensus": "verified"})
    assert vbf.has_llm_verdict({"consensus": "disputed"})
    assert not vbf.has_llm_verdict({"consensus": "preliminary"})
    assert not vbf.has_llm_verdict({})
    # A burst summary is a sequence caption, NOT a per-frame verdict.
    assert not vbf.has_llm_verdict({"burst_summary": "x"})


# ===========================================================================
# A) prioritisation (pure)
# ===========================================================================


def test_prioritise_orders_by_proximity_to_verified():
    verified = [{"id": "v", "ts": 100.0, "consensus": "verified"}]
    far = {"id": "far", "ts": 200.0}
    near = {"id": "near", "ts": 101.0}
    mid = {"id": "mid", "ts": 150.0}
    out = vbf.prioritise_candidates([far, near, mid], verified)
    assert [m["id"] for m in out] == ["near", "mid", "far"]


def test_prioritise_no_verified_falls_back_to_newest_first():
    a = {"id": "a", "ts": 1.0}
    b = {"id": "b", "ts": 3.0}
    c = {"id": "c", "ts": 2.0}
    out = vbf.prioritise_candidates([a, b, c], [])
    assert [m["id"] for m in out] == ["b", "c", "a"]


# ===========================================================================
# A) run_idle_backfill
# ===========================================================================


def test_backfill_upgrades_preliminary_to_verified(gallery):
    eid = _save_preliminary(gallery, 1000.0, labels=("person",))
    client = FakeClient(verdict=Verdict(labels=["person"], description="a person"))
    n = vbf.run_idle_backfill(gallery, client, budget=5)
    assert n == 1
    assert len(client.verify_calls) == 1
    assert _meta(gallery, eid)["consensus"] == "verified"


def test_backfill_marks_disputed_when_llm_denies(gallery):
    eid = _save_preliminary(gallery, 1000.0, labels=("person",))
    client = FakeClient(verdict=Verdict(labels=["dog"], description="just a dog"))
    n = vbf.run_idle_backfill(gallery, client, budget=5)
    assert n == 1
    assert _meta(gallery, eid)["consensus"] == "disputed"


def test_backfill_respects_budget(gallery):
    for i in range(5):
        _save_preliminary(gallery, 1000.0 + i)
    client = FakeClient()
    n = vbf.run_idle_backfill(gallery, client, budget=2)
    assert n == 2
    assert len(client.verify_calls) == 2


def test_backfill_prioritises_near_detection(gallery):
    # A verified frame at t=1000; a far candidate at t=2000 and a near one at
    # t=1001. With budget 1 only the NEAR candidate is upgraded.
    _save_verified(gallery, 1000.0)
    near = _save_preliminary(gallery, 1001.0)
    far = _save_preliminary(gallery, 2000.0)
    client = FakeClient(verdict=Verdict(labels=["person"]))
    n = vbf.run_idle_backfill(gallery, client, budget=1)
    assert n == 1
    assert _meta(gallery, near)["consensus"] in ("verified", "disputed")
    assert _meta(gallery, far)["consensus"] == "preliminary"  # untouched


def test_backfill_noop_when_unconfigured(gallery):
    _save_preliminary(gallery, 1000.0)
    client = FakeClient(configured=False)
    assert vbf.run_idle_backfill(gallery, client, budget=5) == 0
    assert client.verify_calls == []


def test_backfill_noop_when_client_none(gallery):
    _save_preliminary(gallery, 1000.0)
    assert vbf.run_idle_backfill(gallery, None, budget=5) == 0


def test_backfill_noop_when_no_candidates(gallery):
    _save_verified(gallery, 1000.0)        # already has a verdict
    _save_unanalyzed(gallery, 1001.0)      # still in pipeline
    client = FakeClient()
    assert vbf.run_idle_backfill(gallery, client, budget=5) == 0
    assert client.verify_calls == []


def test_backfill_budget_zero_is_noop(gallery):
    _save_preliminary(gallery, 1000.0)
    client = FakeClient()
    assert vbf.run_idle_backfill(gallery, client, budget=0) == 0
    assert client.verify_calls == []


def test_backfill_none_verdict_not_counted(gallery):
    # An endpoint that returns None (transient failure) must NOT consume budget
    # nor restamp the frame — it stays preliminary and is retried next idle.
    eid = _save_preliminary(gallery, 1000.0)
    client = FakeClient(verdicts=[None])
    n = vbf.run_idle_backfill(gallery, client, budget=3)
    assert n == 0
    assert _meta(gallery, eid)["consensus"] == "preliminary"


def test_backfill_failure_isolated(gallery):
    _save_preliminary(gallery, 1000.0)
    _save_preliminary(gallery, 1001.0)
    client = FakeClient(raise_on_verify=True)
    # A verify() raise is swallowed per-frame; the call returns 0 upgrades and
    # never propagates.
    assert vbf.run_idle_backfill(gallery, client, budget=5) == 0


def test_backfill_budget_from_env(gallery, monkeypatch):
    monkeypatch.setenv("REACHY_VISION_BACKFILL_PER_IDLE", "1")
    for i in range(3):
        _save_preliminary(gallery, 1000.0 + i)
    client = FakeClient()
    assert vbf.run_idle_backfill(gallery, client) == 1  # env budget wins


# ===========================================================================
# B) burst grouping (pure)
# ===========================================================================


def _frame(ts, dets=None):
    m = {"id": f"f{ts}", "ts": float(ts)}
    if dets is not None:
        m["detections"] = dets
    return m


def test_group_consecutive_under_threshold_one_sequence():
    frames = [_frame(0), _frame(1), _frame(2)]  # 1s gaps
    seqs = vbf.group_burst_sequences(frames, threshold_s=3.0)
    assert len(seqs) == 1
    assert [m["id"] for m in seqs[0]] == ["f0", "f1", "f2"]


def test_group_gap_breaks_sequence():
    frames = [_frame(0), _frame(1), _frame(10), _frame(11)]
    seqs = vbf.group_burst_sequences(frames, threshold_s=3.0)
    assert len(seqs) == 2
    assert [m["id"] for m in seqs[0]] == ["f0", "f1"]
    assert [m["id"] for m in seqs[1]] == ["f10", "f11"]


def test_group_exact_threshold_gap_breaks():
    # gap == threshold breaks (the boundary is strict-less-than to stay grouped).
    frames = [_frame(0), _frame(3)]
    seqs = vbf.group_burst_sequences(frames, threshold_s=3.0)
    assert len(seqs) == 2


def test_group_singletons():
    frames = [_frame(0), _frame(100), _frame(200)]
    seqs = vbf.group_burst_sequences(frames, threshold_s=3.0)
    assert [len(s) for s in seqs] == [1, 1, 1]


# ===========================================================================
# B) run_burst_summaries
# ===========================================================================


def _save_burst(g, base_ts, n, *, interval=1.0, detect_idx=()):
    """Save ``n`` consecutive burst frames (interval apart). Frames whose index
    is in ``detect_idx`` get a detection annotated; the rest are negatives."""
    ids = []
    for i in range(n):
        eid = _save(g, base_ts + i * interval)
        if i in detect_idx:
            g.annotate(eid, [{"label": "person", "source": "yolo"}])
        else:
            g.mark_analyzed(eid)
        ids.append(eid)
    return ids


def test_summary_written_for_detected_sequence(gallery):
    ids = _save_burst(gallery, 1000.0, 3, interval=1.0, detect_idx=(1,))
    client = FakeClient(summary="a person approaches the front door")
    n = vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5)
    assert n == 1
    assert len(client.summarise_calls) == 1
    # Stored on the representative (the only detected) frame + member ids.
    rep_meta = _meta(gallery, ids[1])
    assert rep_meta["burst_summary"] == "a person approaches the front door"
    assert set(rep_meta["burst_members"]) == set(ids)


def test_no_summary_for_detectionless_sequence(gallery):
    _save_burst(gallery, 1000.0, 3, interval=1.0, detect_idx=())  # all negatives
    client = FakeClient()
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 0
    assert client.summarise_calls == []


def test_no_summary_for_singleton(gallery):
    eid = _save(gallery, 1000.0)
    gallery.annotate(eid, [{"label": "person"}])  # detected but a lone frame
    client = FakeClient()
    # A lone detected frame is not a multi-frame burst sequence.
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 0


def test_summary_caps_at_20_words(gallery):
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    long = " ".join(f"w{i}" for i in range(40))
    client = FakeClient(summary=long)
    vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5)
    entries = gallery.list_entries(show_unconfirmed=True)
    stored = [m["burst_summary"] for m in entries if m.get("burst_summary")][0]
    assert len(stored.split()) == 20


def test_summary_idempotent(gallery):
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    client = FakeClient()
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 1
    # Second pass: already summarised -> skipped.
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 0
    assert len(client.summarise_calls) == 1


def test_summary_noop_when_unconfigured(gallery):
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    client = FakeClient(configured=False)
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 0
    assert client.summarise_calls == []


def test_summary_respects_budget(gallery):
    # Two separate detected bursts (gap between them) -> two sequences; budget 1.
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    _save_burst(gallery, 1100.0, 2, interval=1.0, detect_idx=(0,))
    client = FakeClient()
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=1) == 1


def test_summary_empty_text_not_stored(gallery):
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    client = FakeClient(summary="")
    assert vbf.run_burst_summaries(gallery, client, threshold_s=3.0, budget=5) == 0


# ===========================================================================
# combined run_idle_pass
# ===========================================================================


def test_run_idle_pass_does_both(gallery):
    # A preliminary single frame to backfill + a detected burst to summarise.
    _save_preliminary(gallery, 500.0)
    _save_burst(gallery, 1000.0, 2, interval=1.0, detect_idx=(0,))
    client = FakeClient()
    out = vbf.run_idle_pass(gallery, client, backfill=5, summaries=5,
                            threshold_s=3.0)
    assert out["backfilled"] >= 1
    assert out["summarised"] == 1


def test_run_idle_pass_noop_unconfigured(gallery):
    _save_preliminary(gallery, 500.0)
    client = FakeClient(configured=False)
    out = vbf.run_idle_pass(gallery, client)
    assert out == {"backfilled": 0, "summarised": 0}
    assert client.verify_calls == [] and client.summarise_calls == []


def test_run_idle_pass_noop_client_none(gallery):
    assert vbf.run_idle_pass(gallery, None) == {"backfilled": 0, "summarised": 0}


# ===========================================================================
# C) raw-completion transport (the real VisionLLMClient path, httpx mocked)
# ===========================================================================


def test_summary_text_via_real_client_payload(monkeypatch, tmp_path):
    """Exercise _raw_completion against the REAL VisionLLMClient payload path
    with httpx mocked — so the summary travels the same configured transport as
    a deep pass, the summary prompt is swapped in, and the reply is parsed."""
    import reachy_subconscious_expression_app.core.credentials as creds
    import reachy_subconscious_expression_app.guard.vision_llm as vl

    # Configure the live endpoint via a tmp .env.
    p = tmp_path / ".env"
    creds.write_env_file({
        "VISION_LLM_URL": "http://endpoint.local/v1",
        "VISION_LLM_MODEL": "llava",
        "VISION_LLM_ENABLED": "on",
    }, path=p)
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    vl._boot_env_cache = None

    captured = {}

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"choices": [{"message": {
                "content": "  A person approaches the door.  "}}]}

    import httpx

    def _post(url, **kw):
        captured.update(kw, url=url)
        return _Resp()

    monkeypatch.setattr(httpx, "post", _post)

    client = vl.VisionLLMClient()
    text = vbf._summary_text(client, b"\xff\xd8\xfff", seq=[])
    assert text == "A person approaches the door."
    # The summary PROMPT was swapped into the payload (not the verdict prompt).
    sent_prompt = captured["json"]["messages"][0]["content"][0]["text"]
    assert "summarise" in sent_prompt.lower()
    assert captured["url"].endswith("/chat/completions")


def test_summary_text_blocked_under_lan_for_cloud_url(monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.core.credentials as creds
    import reachy_subconscious_expression_app.guard.vision_llm as vl
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("lan")
    p = tmp_path / ".env"
    creds.write_env_file({
        "VISION_LLM_URL": "https://api.openai.com/v1",
        "VISION_LLM_MODEL": "gpt-4o-mini",
        "VISION_LLM_ENABLED": "on",
    }, path=p)
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    vl._boot_env_cache = None
    posted = []

    def _post(*a, **k):
        posted.append(1)
        raise AssertionError("lan scope must not POST a cloud vision summary")

    import httpx
    monkeypatch.setattr(httpx, "post", _post)
    client = vl.VisionLLMClient()
    assert vbf._summary_text(client, b"\xff\xd8\xfff", seq=[]) == ""
    assert posted == []
    us._cache["key"] = None
    us._cache["data"] = {}


def test_summary_text_returns_empty_when_unconfigured(monkeypatch, tmp_path):
    import reachy_subconscious_expression_app.core.credentials as creds
    import reachy_subconscious_expression_app.guard.vision_llm as vl
    p = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)  # absent file
    vl._boot_env_cache = None
    client = vl.VisionLLMClient()
    # No url/model configured -> _raw_completion bails to "".
    assert vbf._summary_text(client, b"\xff\xd8\xfff", seq=[]) == ""


# ===========================================================================
# C) orchestrator hook — Guardian._guard_idle_vision_pass
# ===========================================================================


@pytest.fixture
def guardian(tmp_path, monkeypatch):
    """A minimal Guardian for hook tests (no robot, no patrol thread)."""
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    from reachy_subconscious_expression_app.core.queue import DesiresQueue
    from reachy_subconscious_expression_app.subconscious.state_machine import (
        State, StateMachine,
    )
    g = orch.Guardian(
        state=StateMachine(initial=State.IDLE),
        queue=DesiresQueue(path=tmp_path / "desires.jsonl"),
    )
    return g


def test_hook_runs_idle_pass_when_configured(guardian, gallery, monkeypatch):
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    import reachy_subconscious_expression_app.guard.vision_backfill as vbf_mod

    client = FakeClient()
    monkeypatch.setattr(orch, "_get_guard_vision_llm", lambda: client)
    seen = {}

    def _spy(gal_arg, client_arg, **kw):
        seen["gallery"] = gal_arg
        seen["client"] = client_arg
        return {"backfilled": 0, "summarised": 0}

    monkeypatch.setattr(vbf_mod, "run_idle_pass", _spy)
    guardian._guard_idle_vision_pass(gallery)
    assert seen["gallery"] is gallery
    assert seen["client"] is client


def test_hook_noop_when_client_none(guardian, gallery, monkeypatch):
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    import reachy_subconscious_expression_app.guard.vision_backfill as vbf_mod

    monkeypatch.setattr(orch, "_get_guard_vision_llm", lambda: None)
    called = {"n": 0}
    monkeypatch.setattr(vbf_mod, "run_idle_pass",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    guardian._guard_idle_vision_pass(gallery)
    assert called["n"] == 0


def test_hook_noop_when_gallery_none(guardian, monkeypatch):
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    import reachy_subconscious_expression_app.guard.vision_backfill as vbf_mod

    called = {"n": 0}
    monkeypatch.setattr(orch, "_get_guard_vision_llm", lambda: FakeClient())
    monkeypatch.setattr(vbf_mod, "run_idle_pass",
                        lambda *a, **k: called.__setitem__("n", called["n"] + 1))
    guardian._guard_idle_vision_pass(None)
    assert called["n"] == 0


def test_hook_failure_isolated(guardian, gallery, monkeypatch):
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    import reachy_subconscious_expression_app.guard.vision_backfill as vbf_mod

    monkeypatch.setattr(orch, "_get_guard_vision_llm", lambda: FakeClient())

    def _boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(vbf_mod, "run_idle_pass", _boom)
    # Must not raise — the hook swallows everything so the patrol never crashes.
    guardian._guard_idle_vision_pass(gallery)


def test_hook_endpoint_gated_real_client_unconfigured(guardian, gallery, monkeypatch, tmp_path):
    """With the REAL (unconfigured) M99 client, the hook calls run_idle_pass but
    it no-ops inside (endpoint-gated) — no verify/summarise ever happens."""
    import reachy_subconscious_expression_app.core.credentials as creds
    import reachy_subconscious_expression_app.guard.vision_llm as vl

    p = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)  # absent -> unconfigured
    vl._boot_env_cache = None
    # Save a candidate so there WOULD be work if configured.
    _save_preliminary(gallery, 1000.0)
    # Force a fresh real client.
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    orch._guard_vision_llm = None
    guardian._guard_idle_vision_pass(gallery)
    # Frame stays preliminary — the endpoint never ran.
    eid = gallery.list_entries(show_unconfirmed=True)[0]["id"]
    assert _meta(gallery, eid)["consensus"] == "preliminary"


# ===========================================================================
# C) throttle / caught-up gating constant
# ===========================================================================


def test_idle_vision_every_constant_is_positive():
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    assert orch._GUARD_IDLE_VISION_EVERY >= 1


def test_idle_vision_every_env_tunable(monkeypatch):
    import reachy_subconscious_expression_app.guardian.orchestrator as orch
    monkeypatch.setenv("REACHY_VISION_BACKFILL_EVERY_TICKS", "7")
    assert orch._guard_idle_vision_every() == 7
    monkeypatch.setenv("REACHY_VISION_BACKFILL_EVERY_TICKS", "garbage")
    assert orch._guard_idle_vision_every() == 4  # malformed -> default
    monkeypatch.setenv("REACHY_VISION_BACKFILL_EVERY_TICKS", "0")
    assert orch._guard_idle_vision_every() == 1  # clamped to >= 1
