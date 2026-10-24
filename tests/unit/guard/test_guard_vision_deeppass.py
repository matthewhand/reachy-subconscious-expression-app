"""M99 — guard vision DEEP-PASS: user-provided LLM-vision endpoint + consensus.

Covers the whole milestone, ALL offline / endpoint fully mocked (the HTTP
client is monkeypatched; no real network, no real camera, no secrets printed):

  * FAST/detector tier re-layer (guard.vision): env-tunable conf default, the
    'quiet' label gate (deferral), person/animal -> deep-pass candidate, Haar
    fallback unchanged.
  * vision_llm client: builds the correct OpenAI-vision payload incl. base64
    data URL; parses the JSON verdict (incl. fenced / list-content shapes);
    masked status never leaks the key; unconfigured -> no-op None; timeout /
    HTTP error / unparseable -> swallowed None; live config roundtrip +
    .env-beats-process-env precedence; the master enable toggle gates it.
  * consensus (guard.gallery): agree -> verified, no-LLM -> preliminary,
    deny -> disputed; the detector labels are stored under `_yolo`; the LLM
    verdict REPLACES `detections`; disputed frames hidden unless show_unconfirmed.
  * patrol trigger (guard.patrol): a configured+worthy hit calls the deep pass
    once and is budgeted per sweep; unconfigured -> detector-only (no deep pass);
    a quiet-only frame defers (no deep pass); the M98 alarm + the alert/announce
    still fire regardless of the deep pass.
  * Settings panel: render + route contract + auth tier + secret canary.

The conftest autouse fixture ``_isolate_credentials_env_file`` points
``credentials.DEFAULT_ENV_FILE`` at a nonexistent tmp file; tests that need
file contents re-point it themselves.
"""

from __future__ import annotations

import base64
import itertools
import json
import os
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.core.credentials as creds
import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.guard import gallery as gal
from reachy_subconscious_expression_app.guard import vision
from reachy_subconscious_expression_app.guard import vision_llm as vl
from reachy_subconscious_expression_app.guard.patrol import (
    PatrolController,
    build_sweep_plan,
)


SECRET = "vlk-fake-test-secret-0099abcd"  # never a real key
FAMILY = (
    "VISION_LLM_URL", "VISION_LLM_MODEL", "VISION_LLM_KEY", "VISION_LLM_ENABLED",
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture
def lan_client():
    """LAN-shaped client IP so the loopback bypass doesn't short-circuit auth."""
    return TestClient(server.app, client=("10.0.0.5", 12345))


@pytest.fixture
def clean_family(monkeypatch):
    for k in FAMILY:
        monkeypatch.delenv(k, raising=False)
    # Reset the resolver cache between tests so a prior file mtime can't leak.
    vl._boot_env_cache = None


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    """A real (initially absent) .env under tmp, wired as the default."""
    p = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    return p


_mtime_seq = itertools.count(1)


def _write_env(p: Path, mapping: dict) -> None:
    creds.write_env_file(mapping, path=p)
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + next(_mtime_seq) * 1_000_000))
    vl._boot_env_cache = None  # force a fresh read (back-to-back writes)


def _configure(env_file: Path, *, key=SECRET, enabled=True):
    m = {
        "VISION_LLM_URL": "http://endpoint.local/v1",
        "VISION_LLM_MODEL": "llava",
        "VISION_LLM_ENABLED": "on" if enabled else "off",
    }
    if key is not None:
        m["VISION_LLM_KEY"] = key
    _write_env(env_file, m)


class _Resp:
    """A fake httpx.Response carrying a canned OpenAI chat-completions body."""

    def __init__(self, content_json: str, *, raise_exc=None):
        self._content = content_json
        self._raise = raise_exc

    def raise_for_status(self):
        if self._raise is not None:
            raise self._raise

    def json(self):
        return {
            "choices": [{"message": {"role": "assistant", "content": self._content}}]
        }


def _mock_post(monkeypatch, captured: dict, resp):
    """Patch httpx.post to record the call and return ``resp`` (or raise it)."""
    import httpx

    def _post(url, **kw):
        captured.update(kw, url=url)
        if isinstance(resp, Exception):
            raise resp
        return resp
    monkeypatch.setattr(httpx, "post", _post)


@dataclass
class FakeDet:
    label: str
    confidence: float = 0.9
    bbox: tuple = (0, 0, 10, 10)
    source: str = "yolo"


# ===========================================================================
# A) FAST/detector tier re-layer
# ===========================================================================


def test_yolo_conf_default_is_env_tunable(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_YOLO_CONF", raising=False)
    d = vision.TieredDetector(yolo_loader=lambda: (lambda f: []))
    assert d._yolo_min_confidence == pytest.approx(0.45)
    monkeypatch.setenv("REACHY_GUARD_YOLO_CONF", "0.6")
    d2 = vision.TieredDetector(yolo_loader=lambda: (lambda f: []))
    assert d2._yolo_min_confidence == pytest.approx(0.6)
    # an explicit constructor value still wins over the env
    d3 = vision.TieredDetector(yolo_loader=lambda: (lambda f: []),
                               yolo_min_confidence=0.2)
    assert d3._yolo_min_confidence == pytest.approx(0.2)


def test_quiet_label_gate_reads_env_live(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_GATE_IGNORE_LABELS", raising=False)
    assert vision.gate_ignore_labels() == set()
    monkeypatch.setenv("REACHY_GUARD_GATE_IGNORE_LABELS", "car, truck ,")
    assert vision.gate_ignore_labels() == {"car", "truck"}


def test_quiet_only_frame_is_not_a_deep_pass_candidate(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GATE_IGNORE_LABELS", "car,truck")
    car = FakeDet("car")
    person = FakeDet("person")
    # quiet-only -> recorded but deferred (not a candidate)
    assert vision.is_deep_pass_candidate([car]) is False
    assert vision.is_quiet("car") is True
    # a person present -> candidate (real subject)
    assert vision.is_deep_pass_candidate([person]) is True
    assert vision.is_deep_pass_candidate([car, person]) is True
    # empty -> not a candidate
    assert vision.is_deep_pass_candidate([]) is False


def test_person_triggers_candidate_with_no_quiet_labels(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_GATE_IGNORE_LABELS", raising=False)
    assert vision.is_deep_pass_candidate([FakeDet("person")]) is True


def test_quiet_labels_are_recorded_not_dropped_by_detect(monkeypatch):
    """A 'car' quiet label is KEPT in detect() output (so the gallery records
    it) even though it's not a deep-pass candidate — it's not dropped as a
    boring class."""
    monkeypatch.setenv("REACHY_GUARD_GATE_IGNORE_LABELS", "car")
    # YOLO reports a car (quiet), a person (interesting), and a chair (boring).
    boxes = [FakeDet("car"), FakeDet("person"), FakeDet("chair")]
    det = vision.TieredDetector(
        yolo_loader=lambda: (lambda f: list(boxes)),
        yolo_min_confidence=0.1,
    )
    out = det.detect(np.zeros((480, 640, 3), dtype=np.uint8), deep_scan=True)
    labels = {d.label for d in out}
    assert "car" in labels       # quiet -> recorded
    assert "person" in labels    # interesting -> kept
    assert "chair" not in labels  # boring -> dropped


def test_haar_fallback_when_yolo_unavailable():
    """A raising YOLO loader degrades to Haar-only; detect never raises."""
    det = vision.TieredDetector(yolo_loader=lambda: (_ for _ in ()).throw(
        RuntimeError("offline")))

    class _FakeCascade:
        def detectMultiScale(self, gray, **kw):
            return [(5, 5, 10, 10)]
    det._cascades = [(_FakeCascade(), "face")]
    out = det.detect(np.zeros((480, 640, 3), dtype=np.uint8), deep_scan=True)
    assert [d.source for d in out] == ["haar"]


# ===========================================================================
# B) vision_llm client
# ===========================================================================


def test_default_unconfigured(clean_family, env_file):
    c = vl.VisionLLMClient()
    assert c.is_configured() is False
    assert vl.is_enabled() is False
    assert c.verify(b"\xff\xd8\xffwhatever") is None  # no-op


def test_is_configured_requires_enable_url_model(clean_family, env_file):
    c = vl.VisionLLMClient()
    _write_env(env_file, {"VISION_LLM_URL": "http://x/v1"})
    assert c.is_configured() is False  # model missing + not enabled
    _write_env(env_file, {"VISION_LLM_URL": "http://x/v1", "VISION_LLM_MODEL": "llava"})
    assert c.is_configured() is False  # enable still off
    _write_env(env_file, {"VISION_LLM_URL": "http://x/v1", "VISION_LLM_MODEL": "llava",
                          "VISION_LLM_ENABLED": "on"})
    assert c.is_configured() is True   # url + model + enabled, no key needed


def test_build_payload_has_base64_data_url(clean_family, env_file):
    c = vl.VisionLLMClient()
    jpeg = b"\xff\xd8\xff hello-bytes"
    payload = c.build_payload(jpeg, model="llava")
    assert payload["model"] == "llava"
    content = payload["messages"][0]["content"]
    kinds = {part["type"] for part in content}
    assert kinds == {"text", "image_url"}
    img = next(p for p in content if p["type"] == "image_url")
    url = img["image_url"]["url"]
    assert url.startswith("data:image/jpeg;base64,")
    decoded = base64.b64decode(url.split(",", 1)[1])
    assert decoded == jpeg
    assert payload["max_tokens"] >= 1
    assert payload["response_format"]["type"] == "json_schema"
    schema = payload["response_format"]["json_schema"]["schema"]
    assert schema["properties"]["person"]["type"] == "boolean"
    assert "holding_weapon" in schema["required"]
    assert "multiple_people" in schema["required"]
    assert "dog" not in schema["required"]


def test_build_payload_json_object_when_env_says_so(clean_family, env_file, monkeypatch):
    monkeypatch.setenv("REACHY_VISION_RESPONSE_FORMAT", "json_object")
    payload = vl.VisionLLMClient().build_payload(b"\xff\xd8", model="gpt-4o-mini")
    assert payload["response_format"] == {"type": "json_object"}


def test_parse_verdict_boolean_questions():
    c = vl.VisionLLMClient()
    v = c.parse_verdict(
        '{"person": true, "holding_weapon": true, "multiple_people": false, '
        '"spoken": "Person holding a weapon. Calling for backup."}')
    assert v is not None
    assert v.labels == ["person", "holding_weapon"]
    assert "weapon" in v.description.lower()
    empty = c.parse_verdict(
        '{"person": false, "holding_weapon": false, "multiple_people": false, '
        '"spoken": ""}')
    assert empty is not None and empty.labels == []
    # No spoken → composed from labels.
    composed = c.parse_verdict(
        '{"person": true, "holding_weapon": false, "multiple_people": true}')
    assert composed is not None
    assert "two people" in composed.description.lower()
    # mixed legacy list still works
    legacy = c.parse_verdict('{"labels": ["Person"], "description": "x"}')
    assert legacy.labels == ["person"] and legacy.description == "x"


def test_compose_alert_line_covers_weapon_and_group():
    assert "weapon" in vl.compose_alert_line(["person", "holding_weapon"]).lower()
    assert "two people" in vl.compose_alert_line(["multiple_people"]).lower()
    assert "armed" in vl.compose_alert_line(
        ["holding_weapon", "multiple_people"]).lower()
    assert vl.compose_alert_line(["dog"]) == ""
    assert vl.compose_alert_line([]) == ""


def test_verify_builds_correct_request_and_parses_verdict(clean_family, env_file, monkeypatch):
    _configure(env_file)
    captured: dict = {}
    _mock_post(monkeypatch, captured,
               _Resp('{"labels": ["person", "dog"], "description": "a person and a dog"}'))
    v = vl.VisionLLMClient().verify(b"\xff\xd8\xffframe")
    assert v is not None
    assert v.labels == ["person", "dog"]
    assert v.description == "a person and a dog"
    # request shape
    assert captured["url"] == "http://endpoint.local/v1/chat/completions"
    assert captured["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert captured["json"]["model"] == "llava"
    assert captured["json"]["messages"][0]["content"][1]["image_url"]["url"].startswith(
        "data:image/jpeg;base64,")


def test_verify_reads_reasoning_content_when_content_empty(
        clean_family, env_file, monkeypatch):
    _configure(env_file)

    class _ReasoningResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"choices": [{"message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": '{"person": true, "holding_weapon": false, "multiple_people": false}',
            }}]}

    _mock_post(monkeypatch, {}, _ReasoningResp())
    v = vl.VisionLLMClient().verify(b"\xff\xd8\xfff")
    assert v is not None and v.labels == ["person"]


def test_verify_no_auth_header_when_no_key(clean_family, env_file, monkeypatch):
    """A LAN Ollama needs no key — no Authorization header is sent."""
    _configure(env_file, key=None)
    captured: dict = {}
    _mock_post(monkeypatch, captured, _Resp('{"labels": []}'))
    vl.VisionLLMClient().verify(b"\xff\xd8\xfff")
    assert "Authorization" not in captured["headers"]


def test_parse_verdict_tolerates_fenced_and_prose():
    c = vl.VisionLLMClient()
    fenced = 'Sure! ```json\n{"labels": ["Person"], "description": "x"}\n``` done'
    v = c.parse_verdict(fenced)
    assert v.labels == ["person"]  # lowercased
    # non-list labels -> None
    assert c.parse_verdict('{"labels": "person"}') is None
    # garbage -> None
    assert c.parse_verdict("not json at all") is None
    assert c.parse_verdict("") is None


def test_verify_swallows_timeout_and_http_error(clean_family, env_file, monkeypatch):
    _configure(env_file)
    import httpx
    # a raised exception (timeout / connection) -> None
    _mock_post(monkeypatch, {}, httpx.ConnectError("boom"))
    assert vl.VisionLLMClient().verify(b"\xff\xd8\xfff") is None
    # raise_for_status raising (HTTP 500) -> None
    _mock_post(monkeypatch, {}, _Resp("{}", raise_exc=RuntimeError("500")))
    assert vl.VisionLLMClient().verify(b"\xff\xd8\xfff") is None


def test_verify_unparseable_reply_returns_none(clean_family, env_file, monkeypatch):
    _configure(env_file)
    _mock_post(monkeypatch, {}, _Resp("I think I see a person but no JSON here"))
    assert vl.VisionLLMClient().verify(b"\xff\xd8\xfff") is None


def test_status_masks_key_and_never_leaks(clean_family, env_file):
    _configure(env_file)
    s = vl.VisionLLMClient().status()
    assert s["configured"] is True
    assert s["enabled"] is True
    assert s["key_set"] is True
    assert s["key_length"] == len(SECRET)
    assert s["key_last4"] == SECRET[-4:]
    assert SECRET not in repr(s)
    assert SECRET[:-4] not in repr(s)


def test_status_hides_last4_for_short_keys(clean_family, env_file):
    _write_env(env_file, {"VISION_LLM_KEY": "tiny"})
    s = vl.VisionLLMClient().status()
    assert s["key_set"] is True
    assert s["key_last4"] == ""


def test_resolver_env_file_beats_stale_process_env(clean_family, env_file, monkeypatch):
    monkeypatch.setenv("VISION_LLM_URL", "http://stale/v1")
    _write_env(env_file, {"VISION_LLM_URL": "http://fresh/v1"})
    assert vl.resolve_env("VISION_LLM_URL") == "http://fresh/v1"


def test_resolver_falls_back_to_process_env(clean_family, env_file, monkeypatch):
    monkeypatch.setenv("VISION_LLM_MODEL", "from-export")
    assert vl.resolve_env("VISION_LLM_MODEL") == "from-export"


def test_enable_toggle_off_disables_even_with_url_model(clean_family, env_file):
    _write_env(env_file, {"VISION_LLM_URL": "http://x/v1", "VISION_LLM_MODEL": "llava",
                          "VISION_LLM_ENABLED": "off"})
    assert vl.VisionLLMClient().is_configured() is False


def test_enabled_cloud_url_blocked_under_lan_scope(
    clean_family, env_file, monkeypatch, tmp_path,
):
    from reachy_subconscious_expression_app.core import processing_scope as ps
    from reachy_subconscious_expression_app.core import user_settings as us

    monkeypatch.delenv("REACHY_PROCESSING_SCOPE", raising=False)
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "us.json"))
    us._cache["key"] = None
    us._cache["data"] = {}
    ps.set_scope("lan")
    _write_env(env_file, {
        "VISION_LLM_URL": "https://api.openai.com/v1",
        "VISION_LLM_MODEL": "gpt-4o-mini",
        "VISION_LLM_ENABLED": "on",
    })
    posted = []

    def _post(*a, **k):
        posted.append((a, k))
        raise AssertionError("lan scope must not POST a cloud vision model")

    import httpx
    monkeypatch.setattr(httpx, "post", _post)
    c = vl.VisionLLMClient()
    assert c.is_configured() is False
    assert c.verify(b"\xff\xd8\xffframe") is None
    assert posted == []
    us._cache["key"] = None
    us._cache["data"] = {}


# ===========================================================================
# C) consensus (guard.gallery)
# ===========================================================================


@pytest.fixture
def gallery(tmp_path):
    g = gal.GuardGallery(root=tmp_path / "gal", max_items=100, max_bytes=10_000_000)
    g.new_session(1000.0)
    return g


def _save_one(g):
    return g.save(b"\xff\xd8\xfffakejpeg", ts=1000.0, body_yaw=0.0, head_hint="level")


def test_consensus_verified_on_agreement(gallery):
    eid = _save_one(gallery)
    ok = gallery.annotate_consensus(
        eid, yolo_detections=[{"label": "person"}],
        llm_labels=["person", "dog"], llm_description="a person and dog")
    assert ok
    meta = json.loads((gallery.root / f"{eid}.json").read_text())
    assert meta["consensus"] == "verified"
    assert meta["_yolo"] == ["person"]
    # LLM verdict REPLACES detections
    assert [d["label"] for d in meta["detections"]] == ["person", "dog"]
    assert all(d["source"] == "llm" for d in meta["detections"])
    assert meta["llm_description"] == "a person and dog"


def test_consensus_preliminary_when_no_llm(gallery):
    eid = _save_one(gallery)
    gallery.annotate(eid, [{"label": "person", "source": "yolo"}])
    ok = gallery.annotate_consensus(
        eid, yolo_detections=[{"label": "person"}], llm_labels=None)
    assert ok
    meta = json.loads((gallery.root / f"{eid}.json").read_text())
    assert meta["consensus"] == "preliminary"
    assert meta["_yolo"] == ["person"]
    # detections kept (not replaced) when no LLM verdict
    assert [d["label"] for d in meta["detections"]] == ["person"]


def test_consensus_disputed_when_llm_denies(gallery):
    eid = _save_one(gallery)
    ok = gallery.annotate_consensus(
        eid, yolo_detections=[{"label": "person"}],
        llm_labels=["dog"], llm_description="just a dog")
    assert ok
    meta = json.loads((gallery.root / f"{eid}.json").read_text())
    assert meta["consensus"] == "disputed"
    assert meta["_yolo"] == ["person"]
    assert [d["label"] for d in meta["detections"]] == ["dog"]


def test_compute_consensus_pure():
    assert gal.compute_consensus(["person"], ["person", "dog"]) == "verified"
    assert gal.compute_consensus(["person"], None) == "preliminary"
    assert gal.compute_consensus(["person"], ["dog"]) == "disputed"
    assert gal.compute_consensus(["person"], []) == "disputed"
    # case-insensitive overlap
    assert gal.compute_consensus(["Person"], ["person"]) == "verified"


def test_list_entries_hides_disputed_unless_flag(gallery):
    e_ok = _save_one(gallery)
    gallery.annotate_consensus(e_ok, yolo_detections=[{"label": "person"}],
                               llm_labels=["person"])
    e_bad = gallery.save(b"\xff\xd8\xffx", ts=1001.0)
    gallery.annotate_consensus(e_bad, yolo_detections=[{"label": "person"}],
                               llm_labels=["dog"])
    # default: disputed hidden
    ids = {m["id"] for m in gallery.list_entries()}
    assert e_ok in ids
    assert e_bad not in ids
    # show_unconfirmed reveals it
    ids2 = {m["id"] for m in gallery.list_entries(show_unconfirmed=True)}
    assert e_bad in ids2


def test_consensus_additive_does_not_touch_prune(gallery, monkeypatch):
    """annotate_consensus is metadata-only; the count cap still enforced by
    save()'s prune unaffected (sanity: a verified frame survives, prune logic
    untouched)."""
    eid = _save_one(gallery)
    gallery.annotate_consensus(eid, yolo_detections=[{"label": "person"}],
                               llm_labels=["person"])
    assert gallery.count() == 1


# ===========================================================================
# D) patrol trigger
# ===========================================================================


@dataclass
class _PDet:
    label: str
    confidence: float = 0.9


class _PatrolRec:
    """Records patrol injections; scripts detect() per cycle."""

    def __init__(self, frames):
        self.frames = list(frames)
        self._i = 0
        self.deep_calls = []
        self.announces = []
        self.alarms = 0
        self.emotions = []

    def pan_to(self, *a): pass
    def capture_frame(self): return object()
    def detect(self, frame):
        i = self._i
        self._i += 1
        return self.frames[i] if i < len(self.frames) else []
    def announce(self, t): self.announces.append(t)
    def track(self, d): pass
    def play_primitive(self, n): pass
    def play_emotion(self, n): self.emotions.append(n)
    def sleep(self, s): pass
    def now(self): return 0.0
    def deep_pass(self, dets): self.deep_calls.append(list(dets))
    def alarm(self): self.alarms += 1


def _make_patrol(rec, **kw):
    return PatrolController(
        pan_to=rec.pan_to, capture_frame=rec.capture_frame, detect=rec.detect,
        announce=rec.announce, track=rec.track, play_primitive=rec.play_primitive,
        play_emotion=rec.play_emotion, sleep=rec.sleep, now=rec.now,
        sweep_plan=build_sweep_plan(), settle_s=0.0, base_delay=0.0,
        **kw,
    )


def test_patrol_configured_person_calls_deep_pass_once(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_GATE_IGNORE_LABELS", raising=False)
    rec = _PatrolRec(frames=[[_PDet("person")]])
    p = _make_patrol(
        rec, deep_pass=rec.deep_pass,
        is_deep_pass_worthy=vision.is_deep_pass_candidate,
        deep_pass_per_sweep=3,
        trigger_light_alarm=rec.alarm,
        alert_emotions=("fear1",), express_on_detection=True,
    )
    p.step()  # sweep cycle: person seen
    assert len(rec.deep_calls) == 1            # deep pass fired once
    assert [d.label for d in rec.deep_calls[0]] == ["person"]
    assert rec.announces                        # alert still announced
    assert rec.alarms == 1                       # M98 alarm still fired
    assert rec.emotions == ["fear1"]             # expression still fired


def test_patrol_unconfigured_is_detector_only(monkeypatch):
    """No deep_pass hook injected (endpoint unconfigured) -> no deep pass, but
    the alert/track still happen (preliminary path)."""
    rec = _PatrolRec(frames=[[_PDet("person")]])
    p = _make_patrol(rec, deep_pass=None,
                     is_deep_pass_worthy=vision.is_deep_pass_candidate)
    p.step()
    assert rec.deep_calls == []
    assert rec.announces  # alert still fired


def test_patrol_quiet_only_defers_no_deep_pass(monkeypatch):
    monkeypatch.setenv("REACHY_GUARD_GATE_IGNORE_LABELS", "car,truck")
    rec = _PatrolRec(frames=[[_PDet("car")]])
    p = _make_patrol(rec, deep_pass=rec.deep_pass,
                     is_deep_pass_worthy=vision.is_deep_pass_candidate,
                     deep_pass_per_sweep=3)
    p.step()
    # quiet-only frame -> deferred: no deep pass...
    assert rec.deep_calls == []
    # ...but the detector hit still locks on / announces (existing behaviour)
    assert rec.announces


def test_patrol_deep_pass_budget_per_sweep(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_GATE_IGNORE_LABELS", raising=False)
    # Every cycle sees a person; budget is 2 per sweep.
    rec = _PatrolRec(frames=[[_PDet("person")]] * 10)
    p = _make_patrol(rec, deep_pass=rec.deep_pass,
                     is_deep_pass_worthy=vision.is_deep_pass_candidate,
                     deep_pass_per_sweep=2,
                     # disable tracking lock so each step re-sweeps + re-detects
                     track_lost_k=1)
    # Drive several sweep cycles. After a detection the controller enters
    # tracking; force back to sweep each time so we exercise the sweep budget.
    for _ in range(6):
        p.tracking = False
        p._tracked_label = None
        p.step()
    # Budget caps deep passes to exactly 2 within the same sweep pass (no wrap
    # here because each detection locks on and we never advance position).
    assert len(rec.deep_calls) == 2


def test_patrol_deep_pass_failure_never_wedges(monkeypatch):
    monkeypatch.delenv("REACHY_GUARD_GATE_IGNORE_LABELS", raising=False)
    rec = _PatrolRec(frames=[[_PDet("person")]])

    def _boom(dets):
        raise RuntimeError("endpoint blew up")
    p = _make_patrol(rec, deep_pass=_boom,
                     is_deep_pass_worthy=vision.is_deep_pass_candidate,
                     deep_pass_per_sweep=3, trigger_light_alarm=rec.alarm)
    p.step()  # must not raise
    # the alert + alarm still fire despite the deep-pass exception
    assert rec.announces
    assert rec.alarms == 1


def test_patrol_deep_pass_budget_resets_on_sweep_wrap(monkeypatch):
    """No-detection cycles advance the sweep; when it wraps to position 0 the
    per-sweep deep-pass budget resets."""
    rec = _PatrolRec(frames=[])  # nothing seen -> pure advance
    p = _make_patrol(rec, deep_pass=rec.deep_pass,
                     is_deep_pass_worthy=vision.is_deep_pass_candidate,
                     deep_pass_per_sweep=3)
    p._deep_pass_count = 3  # pretend budget spent
    n = len(p.sweep_plan)
    for _ in range(n):      # one full sweep wrap
        p.step()
    assert p._deep_pass_count == 0


# ===========================================================================
# E) Settings panel — render + route contract + auth tier + secret canary
# ===========================================================================


def test_settings_panel_renders_unconfigured(client, clean_family, env_file):
    r = client.get("/settings")
    assert r.status_code == 200
    assert 'data-testid="vision-llm-unconfigured"' in r.text
    assert "key not set" in r.text


def test_settings_panel_prepopulates_and_hides_key(client, clean_family, env_file):
    _configure(env_file)
    r = client.get("/settings")
    assert r.status_code == 200
    assert 'value="http://endpoint.local/v1"' in r.text
    assert 'value="llava"' in r.text
    assert 'data-testid="vision-llm-configured"' in r.text
    # secret canary: the key is NEVER in the page; only the last-4 hint shows
    assert SECRET not in r.text
    assert SECRET[:-4] not in r.text
    assert SECRET[-4:] in r.text
    assert 'name="key" value=""' in r.text


def test_save_roundtrips_to_env_file(client, clean_family, env_file):
    r = client.post("/settings/vision_llm/save", json={
        "url": "http://saved.local/v1", "model": "qwen2-vl",
        "key": SECRET, "enabled": True,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["ok"] is True
    assert body["configured"] is True
    assert body["enabled"] is True
    assert body["key_set"] is True
    assert body["key_last4"] == SECRET[-4:]
    stored = creds.read_env_file(env_file)
    assert stored["VISION_LLM_URL"] == "http://saved.local/v1"
    assert stored["VISION_LLM_MODEL"] == "qwen2-vl"
    assert stored["VISION_LLM_KEY"] == SECRET
    assert stored["VISION_LLM_ENABLED"] == "on"
    assert SECRET not in r.text  # never echoed in the response


def test_save_blank_key_keeps_secret(client, clean_family, env_file):
    _configure(env_file)
    r = client.post("/settings/vision_llm/save", json={
        "url": "http://new.local/v1", "model": "llava", "key": "", "enabled": True,
    })
    assert r.json()["ok"] is True
    assert creds.read_env_file(env_file)["VISION_LLM_KEY"] == SECRET


def test_save_clear_key(client, clean_family, env_file):
    _configure(env_file)
    r = client.post("/settings/vision_llm/save", json={
        "url": "http://x/v1", "model": "llava", "key": "", "clear_key": True,
        "enabled": True,
    })
    assert r.json()["ok"] is True
    assert r.json()["key_set"] is False
    assert creds.read_env_file(env_file)["VISION_LLM_KEY"] == ""


def test_save_rejects_newline_with_400(client, clean_family, env_file):
    r = client.post("/settings/vision_llm/save", json={
        "url": "http://x/v1", "model": "llava", "key": "bad\nkey", "enabled": True,
    })
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_test_route_400_when_unconfigured(client, clean_family, env_file):
    r = client.post("/settings/vision_llm/test", json={})
    assert r.status_code == 400
    assert "not configured" in r.json()["error"]


def test_test_route_happy_path_mocked(client, clean_family, env_file, monkeypatch):
    _configure(env_file)
    _mock_post(monkeypatch, {}, _Resp('{"labels": ["person"], "description": "a person"}'))
    r = client.post("/settings/vision_llm/test", json={})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert r.json()["labels"] == ["person"]


def test_test_route_502_when_endpoint_fails(client, clean_family, env_file, monkeypatch):
    _configure(env_file)
    import httpx
    _mock_post(monkeypatch, {}, httpx.ConnectError("unreachable"))
    r = client.post("/settings/vision_llm/test", json={})
    assert r.status_code == 502
    assert r.json()["ok"] is False


def test_test_route_uses_synthetic_jpeg_no_camera(client, clean_family, env_file, monkeypatch):
    """The test route sends a 1x1 synthetic JPEG, NOT a real camera frame."""
    _configure(env_file)
    captured: dict = {}
    _mock_post(monkeypatch, captured, _Resp('{"labels": []}'))
    client.post("/settings/vision_llm/test", json={})
    url = captured["json"]["messages"][0]["content"][1]["image_url"]["url"]
    data = base64.b64decode(url.split(",", 1)[1])
    from reachy_subconscious_expression_app.webui.routers import config_tabs
    assert data == config_tabs._TINY_JPEG  # the canned tiny frame


# ---- auth tiers (M49.6 enforce mode) --------------------------------------


@pytest.fixture
def enforce_auth(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token-test")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token-test")


def test_save_requires_admin_tier(enforce_auth, lan_client, clean_family, env_file):
    """Writes VISION_LLM_KEY -> must match the /credentials/set ADMIN tier."""
    payload = {"url": "http://x/v1", "model": "llava", "key": SECRET, "enabled": True}
    r = lan_client.post("/settings/vision_llm/save", json=payload)
    assert r.status_code == 401
    r = lan_client.post("/settings/vision_llm/save", json=payload,
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 401  # family NOT enough for a secret write
    r = lan_client.post("/settings/vision_llm/save", json=payload,
                        headers={"Authorization": "Bearer adm-token-test"})
    assert r.status_code == 200


def test_test_route_is_family_tier(enforce_auth, lan_client, clean_family, env_file):
    r = lan_client.post("/settings/vision_llm/test", json={})
    assert r.status_code == 401
    r = lan_client.post("/settings/vision_llm/test", json={},
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 400  # authed; just not configured


def test_gallery_route_hides_disputed_unless_show_unconfirmed(client, tmp_path, monkeypatch):
    """The /guard/gallery route hides disputed frames by default and reveals
    them with show_unconfirmed=1 — the consensus filter reaches the UI."""
    root = tmp_path / "gal"
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(root))
    g = gal.GuardGallery(root=root, max_items=100, max_bytes=10_000_000)
    g.new_session(2000.0)
    e_ok = g.save(b"\xff\xd8\xffa", ts=2000.0)
    g.annotate_consensus(e_ok, yolo_detections=[{"label": "person"}],
                         llm_labels=["person"])
    e_bad = g.save(b"\xff\xd8\xffb", ts=2001.0)
    g.annotate_consensus(e_bad, yolo_detections=[{"label": "person"}],
                         llm_labels=["dog"])
    ids = {e["id"] for e in client.get("/guard/gallery").json()["entries"]}
    assert e_ok in ids and e_bad not in ids  # disputed hidden by default
    ids2 = {e["id"] for e in
            client.get("/guard/gallery?show_unconfirmed=1").json()["entries"]}
    assert e_bad in ids2


def test_credentials_family_includes_vision_llm():
    known = creds.known_keys()
    for k in ("VISION_LLM_URL", "VISION_LLM_MODEL", "VISION_LLM_KEY"):
        assert k in known
        assert creds.is_safe_key(k)
    assert creds.is_safe_key("VISION_LLM_ENABLED")
