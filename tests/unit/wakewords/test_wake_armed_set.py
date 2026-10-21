"""M67 — file-backed wake-word armed-set: store, precedence chain, guardian
live re-arm, WebUI routes + template.

Everything offline + faked: the listener is a recording fake (no audio, no
model loads), the store path is redirected per-test by the conftest autouse
``_isolate_wake_armed_set`` fixture so the LIVE robot's armed-set file is
never read or written.
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guardian.orchestrator import (
    DEFAULT_WAKE_MODELS,
    ConsciousHook,
    Guardian,
    resolve_wake_models,
)
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.wakewords import armed_set
from reachy_subconscious_expression_app.wakewords.sensitivity import (
    WakeSensitivitySchedule,
)
from reachy_subconscious_expression_app.webui import server


# ---- store: read/write + forgiving-file behaviour -------------------------

def test_no_file_means_no_override():
    assert armed_set.armed_override() is None
    assert armed_set.default_override() is None
    assert armed_set.file_signature() is None


def test_set_armed_roundtrip_and_atomic_file():
    armed_set.set_armed(["okay_nabu", "hey_mycroft"], default="hey_mycroft")
    p = armed_set.armed_file()
    assert p.exists()
    assert not p.with_suffix(p.suffix + ".tmp").exists()  # atomic replace
    doc = json.loads(p.read_text())
    assert doc == {"armed": ["okay_nabu", "hey_mycroft"], "default": "hey_mycroft"}
    # default-first ordering on read
    assert armed_set.armed_override() == ["hey_mycroft", "okay_nabu"]
    assert armed_set.default_override() == "hey_mycroft"


def test_corrupt_file_is_ignored():
    armed_set.armed_file().write_text("{not json")
    assert armed_set.armed_override() is None


def test_empty_armed_list_in_hand_edited_file_falls_back():
    """Pinned behaviour: an empty set on disk can NOT deafen the robot —
    it is treated as no-override and resolution falls back to env/defaults."""
    armed_set.armed_file().write_text(json.dumps({"armed": []}))
    assert armed_set.armed_override() is None


def test_hand_edited_file_drops_unknown_broken_and_stop(caplog):
    armed_set.armed_file().write_text(json.dumps(
        {"armed": ["okay_nabu", "ghost", "hey_monster", "hey_luna", "stop"]}))
    with caplog.at_level("WARNING"):
        assert armed_set.armed_override() == ["okay_nabu"]
    text = caplog.text
    assert "ghost" in text and "hey_monster" in text and "hey_luna" in text and "stop" in text


def test_hand_edited_file_all_invalid_falls_back():
    armed_set.armed_file().write_text(json.dumps(
        {"armed": ["ghost", "hey_monster"]}))
    assert armed_set.armed_override() is None


def test_effective_default_prefers_stored_choice_when_armed():
    armed_set.set_armed(["okay_nabu", "hey_mycroft"], default="hey_mycroft")
    assert armed_set.effective_default(["hey_mycroft", "okay_nabu"]) == "hey_mycroft"


def test_effective_default_falls_back_to_list_head():
    assert armed_set.effective_default(["okay_nabu", "hey_mycroft"]) == "okay_nabu"
    # stored default that is no longer armed is ignored
    armed_set.armed_file().write_text(json.dumps(
        {"armed": ["okay_nabu"], "default": "hey_mycroft"}))
    assert armed_set.effective_default(["okay_nabu"]) == "okay_nabu"


def test_file_signature_changes_on_write_and_delete():
    assert armed_set.file_signature() is None
    armed_set.set_armed(["okay_nabu"])
    sig1 = armed_set.file_signature()
    assert sig1 is not None
    armed_set.set_armed(["okay_nabu", "hey_mycroft"])
    assert armed_set.file_signature() != sig1
    armed_set.armed_file().unlink()
    assert armed_set.file_signature() is None


# ---- set_armed validation (the route's 400s ride these) -------------------

def test_set_armed_refuses_empty_set():
    with pytest.raises(ValueError, match="at least one"):
        armed_set.set_armed([])


def test_set_armed_rejects_unknown_model():
    with pytest.raises(ValueError, match="unknown wake model 'ghost'"):
        armed_set.set_armed(["okay_nabu", "ghost"])


def test_set_armed_refuses_when_known_empty():
    """Write path hard-rejects when the available-model list is empty
    (registry failure / empty available=) — never write unverified names."""
    with pytest.raises(ValueError, match="no known models available"):
        armed_set.set_armed(["okay_nabu"], available={})


def test_set_armed_rejects_hey_monster_with_explanation():
    with pytest.raises(ValueError, match="pymicro_wakeword"):
        armed_set.set_armed(["hey_monster"])


def test_set_armed_rejects_stop_word():
    with pytest.raises(ValueError, match="stop-word"):
        armed_set.set_armed(["okay_nabu", "stop"])


def test_set_armed_rejects_default_outside_set():
    with pytest.raises(ValueError, match="default 'totally_fake_wake' must be one of"):
        armed_set.set_armed(["okay_nabu"], default="totally_fake_wake")


def test_set_armed_dedupes_and_strips():
    doc = armed_set.set_armed([" okay_nabu ", "okay_nabu", "hey_mycroft"])
    assert doc["armed"] == ["okay_nabu", "hey_mycroft"]


# ---- precedence chain: file > env > defaults ------------------------------

def test_resolve_defaults_when_no_file_no_env(monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    assert resolve_wake_models() == list(DEFAULT_WAKE_MODELS)


def test_resolve_env_beats_defaults(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    assert resolve_wake_models() == ["hey_mycroft"]


def test_resolve_file_beats_env(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    armed_set.set_armed(["okay_nabu", "hey_mycroft"], default="hey_mycroft")
    assert resolve_wake_models() == ["hey_mycroft", "okay_nabu"]


def test_resolve_falls_back_to_env_when_file_unusable(monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    armed_set.armed_file().write_text(json.dumps({"armed": ["ghost"]}))
    assert resolve_wake_models() == ["hey_mycroft"]


def test_resolve_explicit_env_value_arg_skips_file():
    """Tests that pass env_value ask for env-parse semantics specifically."""
    armed_set.set_armed(["hey_mycroft"])
    assert resolve_wake_models("okay_nabu") == ["okay_nabu"]
    assert resolve_wake_models("") == list(DEFAULT_WAKE_MODELS)


def test_guardian_ctor_picks_up_file_override(monkeypatch, tmp_path):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    armed_set.set_armed(["hey_mycroft", "okay_nabu"], default="okay_nabu")
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook())
    assert g.wake_models == ["okay_nabu", "hey_mycroft"]
    assert g.wake_model == "okay_nabu"


# ---- guardian live re-arm on file change ----------------------------------

class FakeListener:
    """Recording stand-in for WakeWordListener (no audio, no model loads)."""

    def __init__(self, model_name, on_detected=None, *, sensitivity=None,
                 **kwargs):
        self.model_names = (
            [model_name] if isinstance(model_name, str) else list(model_name))
        self.model_name = self.model_names[0]
        self.on_detected = on_detected
        self._sensitivity = sensitivity or WakeSensitivitySchedule()
        self._armed = True
        self.started = False
        self.stopped = False

    def start(self):
        self.started = True

    def stop(self, timeout=2.0):
        self.stopped = True

    def pause(self):
        self._armed = False

    def resume(self):
        self._armed = True

    def is_armed(self):
        return self._armed

    @property
    def sensitivity_schedule(self):
        return self._sensitivity


@pytest.fixture
def rearm_guardian(tmp_path, monkeypatch):
    """A Guardian wired as run() would leave it, but with FakeListeners."""
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook())
    g._listener_factory = FakeListener
    g._listener = FakeListener(g.wake_models, on_detected=g._on_wake_event)
    g._listener.start()
    g._wake_armed_sig = armed_set.file_signature()
    return g


def test_poll_noop_when_file_unchanged(rearm_guardian):
    g = rearm_guardian
    old = g._listener
    assert g._poll_wake_armed_set() is False
    assert g._listener is old and not old.stopped


def test_poll_rearms_on_file_change(rearm_guardian):
    g = rearm_guardian
    old = g._listener
    armed_set.set_armed(["hey_mycroft", "okay_nabu"], default="hey_mycroft")
    assert g._poll_wake_armed_set() is True
    assert old.stopped
    assert g._listener is not old
    assert g._listener.started
    assert g._listener.model_names == ["hey_mycroft", "okay_nabu"]
    assert g.wake_models == ["hey_mycroft", "okay_nabu"]
    assert g.wake_model == "hey_mycroft"
    # injected clock-free idempotence: a second poll with no new write is a noop
    assert g._poll_wake_armed_set() is False


def test_poll_rearm_carries_pause_state_and_sensitivity(rearm_guardian):
    g = rearm_guardian
    old = g._listener
    old.pause()                      # conversation active (M59.7)
    schedule = old.sensitivity_schedule
    schedule.engage(1000.0)          # M89 curve engaged (sleep committed)
    armed_set.set_armed(["okay_nabu"])
    assert g._poll_wake_armed_set() is True
    new = g._listener
    assert new is not old
    assert new.is_armed() is False                  # pause carried over
    assert new.sensitivity_schedule is schedule     # SAME schedule object
    assert new.sensitivity_schedule.is_locked(1001.0)  # still in lockout


def test_poll_rearms_on_file_delete_back_to_defaults(rearm_guardian, monkeypatch):
    g = rearm_guardian
    armed_set.set_armed(["hey_mycroft"])
    assert g._poll_wake_armed_set() is True
    assert g.wake_models == ["hey_mycroft"]
    armed_set.armed_file().unlink()
    assert g._poll_wake_armed_set() is True
    assert g.wake_models == list(DEFAULT_WAKE_MODELS)


def test_poll_skips_change_that_resolves_to_same_set(rearm_guardian):
    g = rearm_guardian
    old = g._listener
    # file content == current resolved set -> signature changes, models don't
    armed_set.set_armed(list(DEFAULT_WAKE_MODELS),
                        default=DEFAULT_WAKE_MODELS[0])
    assert g._poll_wake_armed_set() is False
    assert g._listener is old and not old.stopped


def test_poll_skipped_when_ctor_pinned_models(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook(),
                 wake_model=["okay_nabu"])
    g._listener_factory = FakeListener
    g._listener = FakeListener(g.wake_models)
    armed_set.set_armed(["hey_mycroft"])
    assert g._poll_wake_armed_set() is False
    assert g.wake_models == ["okay_nabu"]


def test_poll_skipped_before_listener_exists(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.IDLE),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=ConsciousHook())
    armed_set.set_armed(["hey_mycroft"])
    assert g._poll_wake_armed_set() is False


def test_rearm_failure_keeps_old_listener(rearm_guardian):
    g = rearm_guardian
    old = g._listener

    def _boom(*a, **k):
        raise RuntimeError("factory exploded")

    g._listener_factory = _boom
    armed_set.set_armed(["hey_mycroft"])
    assert g._poll_wake_armed_set() is False
    assert g._listener is old
    assert g.wake_models != ["hey_mycroft"]  # set untouched on failure


# ---- WebUI routes ----------------------------------------------------------

@pytest.fixture
def client():
    return TestClient(server.app)


def test_get_wake_armed_defaults(client, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    r = client.get("/wake_words/armed")
    assert r.status_code == 200
    b = r.json()
    assert b["armed"] == list(DEFAULT_WAKE_MODELS)
    assert b["default"] == "okay_nabu"
    assert b["source"] == "defaults"
    assert "hey_monster" in b["broken"]
    assert b["stop_word"] == "stop"
    assert "okay_nabu" in b["available"]


def test_get_wake_armed_reports_env_source(client, monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    b = client.get("/wake_words/armed").json()
    assert b["armed"] == ["hey_mycroft"]
    assert b["source"] == "env"


def test_post_wake_armed_persists_and_wins_precedence(client, monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODELS", "hey_mycroft")
    r = client.post("/wake_words/armed", json={
        "armed": ["okay_nabu", "hey_mycroft"], "default": "hey_mycroft"})
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True
    assert b["armed"] == ["hey_mycroft", "okay_nabu"]  # default-first
    assert b["default"] == "hey_mycroft"
    assert b["source"] == "file"
    # the guardian-facing resolver sees the same thing
    assert resolve_wake_models() == ["hey_mycroft", "okay_nabu"]
    # and the GET reflects it
    assert client.get("/wake_words/armed").json()["armed"] == [
        "hey_mycroft", "okay_nabu"]


def test_post_wake_armed_400_on_empty_set(client):
    r = client.post("/wake_words/armed", json={"armed": []})
    assert r.status_code == 400
    assert "at least one" in r.json()["error"]


def test_post_wake_armed_400_on_unknown_model(client):
    r = client.post("/wake_words/armed", json={"armed": ["ghost"]})
    assert r.status_code == 400
    assert "unknown wake model" in r.json()["error"]


def test_post_wake_armed_400_on_hey_monster(client):
    r = client.post("/wake_words/armed",
                    json={"armed": ["okay_nabu", "hey_monster"]})
    assert r.status_code == 400
    assert "pymicro_wakeword" in r.json()["error"]


def test_post_wake_armed_400_on_stop_word(client):
    r = client.post("/wake_words/armed", json={"armed": ["stop"]})
    assert r.status_code == 400
    assert "stop-word" in r.json()["error"]


def test_post_wake_armed_400_on_default_outside_set(client):
    r = client.post("/wake_words/armed",
                    json={"armed": ["okay_nabu"], "default": "totally_fake_wake"})
    assert r.status_code == 400
    assert "must be one of" in r.json()["error"]


def test_post_wake_armed_422_on_extra_field(client):
    r = client.post("/wake_words/armed",
                    json={"armed": ["okay_nabu"], "bogus": 1})
    assert r.status_code == 422


# ---- template render -------------------------------------------------------

def test_wake_words_tab_renders_interactive_controls(client, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    r = client.get("/wake_words")
    assert r.status_code == 200
    t = r.text
    # per-model toggle + default picker testids
    assert 'data-testid="wake-toggle-okay_nabu"' in t
    assert 'data-testid="wake-default-okay_nabu"' in t
    # armed-count display + save + source badge
    assert 'data-testid="wake-armed-count"' in t
    assert 'data-testid="wake-save"' in t
    assert 'data-testid="wake-armed-source">defaults<' in t
    # broken-model badge for hey_monster (disabled, explained)
    assert 'data-testid="wake-broken-badge"' in t
    assert "cannot listen" in t
    # Thresholds are display-only honesty (not stored / not POSTed)
    assert "w.threshold" not in t
    assert "thresholds: this.thresholds" not in t
    assert "not stored" in t.lower()
    assert "isArmed(" in t
    assert "$root.armed" not in t
    assert "changeLibrary" in t
    # M64 seam: mode column is rendered
    assert "guard toggle (action)" in t
    assert "help / announce (action)" in t
    # seeded Alpine state carries the armed set + default
    for name in DEFAULT_WAKE_MODELS:
        assert f"'{name}'," in t
    assert "def: 'okay_nabu'" in t


def test_wake_words_tab_reflects_file_override(client):
    armed_set.set_armed(["hey_mycroft"], default="hey_mycroft")
    t = client.get("/wake_words").text
    assert 'data-testid="wake-armed-source">file<' in t
    assert "armed: ['hey_mycroft',]" in t
    assert "def: 'hey_mycroft'" in t
