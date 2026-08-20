"""M64 — wakeword → MODE routing: file-backed map, guardian dispatch,
capabilities display seam, WebUI routes + template, and the alexa-arming
verdict pin.

Everything offline + faked. The store path is redirected per-test by the
conftest autouse ``_isolate_wake_mode_map`` fixture so the LIVE robot's
mode-map file is never read or written (the running guardian consults it on
every wake event).
"""

from __future__ import annotations

import json
import logging

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.core import capabilities
from reachy_subconscious_expression_app.core.capabilities import (
    GUARD_WAKE_MODEL,
    HA_ASSIST_MODE_LABEL,
    HELP_WAKE_MODEL,
    wake_mode_for,
)
from reachy_subconscious_expression_app.guardian.orchestrator import (
    DEFAULT_WAKE_MODELS,
    ConsciousHook,
    Guardian,
)
from reachy_subconscious_expression_app.identity.personas import current_persona
from reachy_subconscious_expression_app.core.queue import DesiresQueue
from reachy_subconscious_expression_app.subconscious.state_machine import (
    State,
    StateMachine,
)
from reachy_subconscious_expression_app.wakewords import mode_map
from reachy_subconscious_expression_app.wakewords.registry import list_models
from reachy_subconscious_expression_app.webui import server


# ---- store: defaults + forgiving reads ------------------------------------

def test_no_file_means_no_overrides_and_shipped_defaults():
    assert mode_map.mode_overrides() == {}
    # every model defaults to expressive_chat...
    assert mode_map.mode_for("okay_nabu") == mode_map.MODE_EXPRESSIVE_CHAT
    assert mode_map.mode_for("hey_luna") == mode_map.MODE_EXPRESSIVE_CHAT
    # ...except hey_home_assistant, which ships pointing at (pending) M65.
    assert mode_map.mode_for("hey_home_assistant") == mode_map.MODE_HA_ASSIST


def test_default_map_only_targets_real_bundled_models():
    """The spec said 'hey_home_assistant (if such a model exists — verify
    against the actual available model set)'. Verify: every DEFAULT_MODE_MAP
    key is a real bundled model, and hey_home_assistant IS one."""
    available = set(list_models().keys())
    assert "hey_home_assistant" in available
    for name in mode_map.DEFAULT_MODE_MAP:
        assert name in available, f"default map names ghost model {name!r}"


def test_set_mode_roundtrip_and_atomic_file():
    mode_map.set_mode("hey_luna", "ha_assist")
    p = mode_map.mode_file()
    assert p.exists()
    assert not p.with_suffix(p.suffix + ".tmp").exists()  # atomic replace
    assert json.loads(p.read_text()) == {"hey_luna": "ha_assist"}
    assert mode_map.mode_for("hey_luna") == mode_map.MODE_HA_ASSIST
    # second write merges, doesn't clobber
    mode_map.set_mode("okay_nabu", "ha_assist")
    assert mode_map.mode_overrides() == {
        "hey_luna": "ha_assist", "okay_nabu": "ha_assist"}


def test_explicit_expressive_chat_entry_overrides_ha_default():
    """File > defaults: the operator can re-point hey_home_assistant BACK to
    plain chat even though its built-in default is ha_assist."""
    mode_map.set_mode("hey_home_assistant", "expressive_chat")
    assert (mode_map.mode_for("hey_home_assistant")
            == mode_map.MODE_EXPRESSIVE_CHAT)


def test_corrupt_file_is_ignored():
    mode_map.mode_file().write_text("{not json")
    assert mode_map.mode_overrides() == {}
    assert mode_map.mode_for("okay_nabu") == mode_map.MODE_EXPRESSIVE_CHAT


def test_non_object_json_is_ignored():
    mode_map.mode_file().write_text(json.dumps(["okay_nabu"]))
    assert mode_map.mode_overrides() == {}


def test_hand_edited_file_drops_bad_entries_forgivingly(caplog):
    """Unknown modes/models, action words and the stop word are dropped with
    a WARN; the surviving entries still apply (a typo never breaks routing)."""
    mode_map.mode_file().write_text(json.dumps({
        "hey_luna": "ha_assist",          # valid — survives
        "okay_nabu": "teleport",          # unknown mode
        "ghost": "ha_assist",             # unknown model
        GUARD_WAKE_MODEL: "ha_assist",    # action word (guard toggle)
        HELP_WAKE_MODEL: "ha_assist",     # action word (help/announce)
        "stop": "ha_assist",              # stop word
    }))
    with caplog.at_level("WARNING"):
        assert mode_map.mode_overrides() == {"hey_luna": "ha_assist"}
    text = caplog.text
    assert "teleport" in text and "ghost" in text
    assert GUARD_WAKE_MODEL in text and HELP_WAKE_MODEL in text
    assert "stop" in text


def test_effective_modes_excludes_action_and_stop_words():
    modes = mode_map.effective_modes()
    assert GUARD_WAKE_MODEL not in modes
    assert HELP_WAKE_MODEL not in modes
    assert "stop" not in modes
    assert modes["okay_nabu"] == "expressive_chat"
    assert modes["hey_home_assistant"] == "ha_assist"


# ---- set_mode validation (the route's 400s ride these) ---------------------

def test_set_mode_rejects_unknown_mode():
    with pytest.raises(ValueError, match="unknown mode 'teleport'"):
        mode_map.set_mode("okay_nabu", "teleport")


def test_set_mode_rejects_unknown_model():
    with pytest.raises(ValueError, match="unknown wake model 'ghost'"):
        mode_map.set_mode("ghost", "ha_assist")


def test_set_mode_rejects_stop_word():
    with pytest.raises(ValueError, match="stop-word"):
        mode_map.set_mode("stop", "expressive_chat")


def test_set_mode_rejects_action_words():
    """Action words are a THIRD mapping kind: they dispatch in
    _on_wake_event BEFORE persona/mode resolution, so a mode entry could
    never take effect — refuse the write instead of lying."""
    with pytest.raises(ValueError, match="ACTION wake-word"):
        mode_map.set_mode(GUARD_WAKE_MODEL, "expressive_chat")
    with pytest.raises(ValueError, match="ACTION wake-word"):
        mode_map.set_mode(HELP_WAKE_MODEL, "ha_assist")


def test_set_mode_drops_junk_entries_on_rewrite():
    mode_map.mode_file().write_text(json.dumps(
        {"okay_nabu": "teleport", "hey_luna": "ha_assist"}))
    mode_map.set_mode("hey_mycroft", "ha_assist")
    assert json.loads(mode_map.mode_file().read_text()) == {
        "hey_luna": "ha_assist", "hey_mycroft": "ha_assist"}


# ---- guardian dispatch ------------------------------------------------------

class RecordingHook(ConsciousHook):
    def __init__(self) -> None:
        self.events: list[str] = []
    def start(self) -> None: self.events.append("start")
    def stop(self) -> None: self.events.append("stop")


@pytest.fixture
def sleeping_guardian(tmp_path, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    g = Guardian(state=StateMachine(initial=State.SLEEPING),
                 queue=DesiresQueue(path=tmp_path / "q.jsonl"),
                 conscious=RecordingHook())
    g._spawn_subconscious = lambda: None
    return g


def test_expressive_chat_wake_is_the_unchanged_path(sleeping_guardian, caplog):
    """Persona resolution + wake transition for an expressive_chat word are
    byte-identical to pre-M64 — and no ha_assist fallback WARN fires."""
    g = sleeping_guardian
    with caplog.at_level(logging.WARNING, logger="guardian"):
        g._on_wake_event("okay_nabu", 0.95)
    assert g.state.current == State.LISTENING
    assert current_persona().id == "okay_nabu"
    assert "ha_assist" not in caplog.text


def test_ha_assist_stub_warns_m65_and_falls_back(sleeping_guardian, caplog):
    """THE M65 LANDING-SITE PIN: a wake routed to ha_assist WARNs that M65
    is not built and falls back to the full expressive-chat path (state
    transition + persona switch intact — the wake is never swallowed)."""
    mode_map.set_mode("hey_luna", "ha_assist")
    g = sleeping_guardian
    with caplog.at_level(logging.WARNING, logger="guardian"):
        g._on_wake_event("hey_luna", 0.95)
    assert "ha_assist" in caplog.text and "M65" in caplog.text
    assert "falling back to expressive_chat" in caplog.text
    assert g.state.current == State.LISTENING
    assert current_persona().id == "hey_luna"


def test_hey_home_assistant_default_routes_ha_assist(sleeping_guardian, caplog):
    """No file at all: the shipped default sends hey_home_assistant through
    the ha_assist stub (WARN + fallback, persona Casey still resolves)."""
    g = sleeping_guardian
    with caplog.at_level(logging.WARNING, logger="guardian"):
        g._on_wake_event("hey_home_assistant", 0.95)
    assert "ha_assist" in caplog.text and "M65" in caplog.text
    assert g.state.current == State.LISTENING
    assert current_persona().id == "hey_home_assistant"


def test_action_words_dispatch_before_mode_resolution(sleeping_guardian, caplog):
    """Action-word precedence untouched: even a hand-edited mode entry for
    the guard/help words is irrelevant — _on_wake_event hits the action
    handlers first and mode resolution never runs for them."""
    mode_map.mode_file().write_text(json.dumps({
        GUARD_WAKE_MODEL: "ha_assist", HELP_WAKE_MODEL: "ha_assist"}))
    g = sleeping_guardian
    calls = []
    g._handle_guard_wake = lambda m: calls.append(("guard", m))
    g._handle_help_wake = lambda m: calls.append(("help", m))
    with caplog.at_level(logging.WARNING, logger="guardian"):
        g._on_wake_event(GUARD_WAKE_MODEL, 0.95)
        g._on_wake_event(HELP_WAKE_MODEL, 0.95)
    assert calls == [("guard", GUARD_WAKE_MODEL), ("help", HELP_WAKE_MODEL)]
    assert "M65" not in caplog.text          # stub never ran
    assert g.state.current == State.SLEEPING  # no chat path either


def test_mode_resolution_failure_degrades_to_chat(sleeping_guardian,
                                                  monkeypatch, caplog):
    """Belt-and-braces: if mode resolution somehow raises, the wake still
    lands on the historical expressive-chat path (a wake is never lost)."""
    # The mode-resolution fallback moved into the WakeRouter collaborator; patch
    # the seam it resolves live + read its logger (behaviour is unchanged: a
    # raising mode_for still lands the wake on the expressive-chat path).
    from reachy_subconscious_expression_app.guardian import wake_router
    monkeypatch.setattr(wake_router.wake_mode_map, "mode_for",
                        lambda *a, **k: 1 / 0)
    g = sleeping_guardian
    with caplog.at_level(logging.ERROR, logger="wake_router"):
        g._on_wake_event("okay_nabu", 0.95)
    assert "defaulting to expressive_chat" in caplog.text
    assert g.state.current == State.LISTENING


def test_ha_assist_handler_is_the_named_landing_site(sleeping_guardian):
    """M65 replaces _handle_ha_assist_wake's BODY; pin that the stub today
    delegates to _handle_expressive_chat_wake with the same signature."""
    g = sleeping_guardian
    seen = []
    g._handle_expressive_chat_wake = lambda m, s: seen.append((m, s))
    g._handle_ha_assist_wake("hey_luna", 0.91)
    assert seen == [("hey_luna", 0.91)]


# ---- capabilities.wake_mode_for (the repointed display seam) ---------------

def test_action_and_stop_display_strings_unchanged():
    assert wake_mode_for(HELP_WAKE_MODEL) == "help / announce (action)"
    assert wake_mode_for(GUARD_WAKE_MODEL) == "guard toggle (action)"
    assert wake_mode_for("stop") == "stop word"


def test_chat_words_still_display_their_persona():
    assert wake_mode_for("okay_nabu") == "chat — Nabu"
    assert wake_mode_for("hey_luna") == "chat — Luna"
    assert wake_mode_for("totally_unknown") == "unassigned"


def test_ha_assist_words_display_the_pending_label():
    # shipped default
    assert wake_mode_for("hey_home_assistant") == HA_ASSIST_MODE_LABEL
    assert "M65 pending" in HA_ASSIST_MODE_LABEL
    # follows the live map in BOTH directions
    mode_map.set_mode("hey_luna", "ha_assist")
    mode_map.set_mode("hey_home_assistant", "expressive_chat")
    assert wake_mode_for("hey_luna") == HA_ASSIST_MODE_LABEL
    assert wake_mode_for("hey_home_assistant") == "chat — Casey"


# ---- WebUI routes -----------------------------------------------------------

@pytest.fixture
def client():
    return TestClient(server.app)


def test_get_wake_armed_includes_mode_map(client, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    b = client.get("/wake_words/armed").json()
    assert b["modes"]["okay_nabu"] == "expressive_chat"
    assert b["modes"]["hey_home_assistant"] == "ha_assist"
    # action words + stop word are NOT routable and NOT in the map
    assert GUARD_WAKE_MODEL not in b["modes"]
    assert HELP_WAKE_MODEL not in b["modes"]
    assert "stop" not in b["modes"]
    assert b["mode_options"] == ["expressive_chat", "ha_assist", "idle"]


def test_post_wake_mode_persists_and_routes(client):
    r = client.post("/wake_words/mode",
                    json={"model": "hey_luna", "mode": "ha_assist"})
    assert r.status_code == 200
    b = r.json()
    assert b["ok"] is True
    assert b["modes"]["hey_luna"] == "ha_assist"
    # the guardian-facing resolver sees the same thing
    assert mode_map.mode_for("hey_luna") == "ha_assist"
    # and the GET reflects it
    assert client.get("/wake_words/armed").json()["modes"]["hey_luna"] == \
        "ha_assist"


def test_post_wake_mode_400_on_unknown_mode(client):
    r = client.post("/wake_words/mode",
                    json={"model": "okay_nabu", "mode": "teleport"})
    assert r.status_code == 400
    assert "unknown mode" in r.json()["error"]


def test_post_wake_mode_400_on_unknown_model(client):
    r = client.post("/wake_words/mode",
                    json={"model": "ghost", "mode": "ha_assist"})
    assert r.status_code == 400
    assert "unknown wake model" in r.json()["error"]


def test_post_wake_mode_400_on_stop_word(client):
    r = client.post("/wake_words/mode",
                    json={"model": "stop", "mode": "expressive_chat"})
    assert r.status_code == 400
    assert "stop-word" in r.json()["error"]


def test_post_wake_mode_400_on_action_words(client):
    for word in (GUARD_WAKE_MODEL, HELP_WAKE_MODEL):
        r = client.post("/wake_words/mode",
                        json={"model": word, "mode": "ha_assist"})
        assert r.status_code == 400
        assert "ACTION wake-word" in r.json()["error"]


def test_post_wake_mode_422_on_extra_field(client):
    r = client.post("/wake_words/mode",
                    json={"model": "okay_nabu", "mode": "ha_assist",
                          "bogus": 1})
    assert r.status_code == 422


# ---- template render --------------------------------------------------------

def test_wake_tab_renders_editable_mode_column(client, monkeypatch):
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    t = client.get("/wake_words").text
    # routable rows get a select, seeded with the routed mode
    assert 'data-testid="wake-mode-okay_nabu"' in t
    assert 'data-testid="wake-mode-hey_luna"' in t
    # ha_assist is selectable but marked pending (M64 spec wording)
    assert "ha_assist (falls back — M65 pending)" in t
    # action words + stop keep their STATIC mode text — no select
    assert f'data-testid="wake-mode-{GUARD_WAKE_MODEL}"' not in t
    assert f'data-testid="wake-mode-{HELP_WAKE_MODEL}"' not in t
    assert 'data-testid="wake-mode-stop"' not in t
    assert "guard toggle (action)" in t
    assert "help / announce (action)" in t
    # the footnote no longer claims the column is informational-only
    assert "informational today" not in t


def test_wake_tab_select_follows_the_live_map(client):
    mode_map.set_mode("hey_luna", "ha_assist")
    t = client.get("/wake_words").text
    luna = t.split('data-testid="wake-mode-hey_luna"')[1].split("</select>")[0]
    assert "selected>ha_assist (not yet available" in luna
    # an expressive_chat row keeps chat selected
    nabu = t.split('data-testid="wake-mode-okay_nabu"')[1].split("</select>")[0]
    assert "selected>expressive_chat" in nabu


# ---- the alexa-arming verdict (M61 worker's audit finding) ------------------

def test_alexa_is_deliberately_armed_as_the_guard_action_word():
    """VERDICT (M64): arming IS intended — M86 deliberately added alexa to
    DEFAULT_WAKE_MODELS as the guard-toggle ACTION word (commit 26bf2be),
    the live robot runs on these defaults (no armed-set file, no env
    override) and guard mode is in real use. The stale claim was the
    OVERVIEW copy, written at M26.1 when alexa really was left out."""
    assert GUARD_WAKE_MODEL == "alexa"
    assert GUARD_WAKE_MODEL in DEFAULT_WAKE_MODELS


def test_overview_copy_matches_the_alexa_reality(client, monkeypatch):
    """No stale copy claiming Guard wake is intentionally disarmed."""
    monkeypatch.delenv("REACHY_WAKE_MODELS", raising=False)
    t = client.get("/glance").text
    assert "intentionally not armed" not in t
    # Guard is a first-class Operating Mode (panel + mode pad)
    assert 'data-testid="mode-guard"' in t or "Guard" in t


def test_ok_nabu_alias_mode_for(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_WAKE_MODE_FILE", str(tmp_path / "wake-modes.json"))
    assert mode_map.normalize_wake_model("ok nabu") == "okay_nabu"
    assert mode_map.normalize_wake_model("OK_Nabu") == "okay_nabu"
    assert mode_map.mode_for("ok nabu") == mode_map.MODE_EXPRESSIVE_CHAT


def test_file_idle_mode_is_honoured(tmp_path, monkeypatch):
    p = tmp_path / "wake-modes.json"
    monkeypatch.setenv("REACHY_WAKE_MODE_FILE", str(p))
    mode_map.set_mode("hey_luna", "idle")
    assert mode_map.mode_for("hey_luna") == mode_map.MODE_IDLE
    assert mode_map.mode_for("okay_nabu") == mode_map.MODE_EXPRESSIVE_CHAT
