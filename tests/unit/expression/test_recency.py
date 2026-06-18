"""M66 — primitive recency anti-repetition.

Covers the file-backed store (decay math with an injected clock, recovery
over time, per-kind separation, ring-buffer caps + pruning, atomic
persistence, corrupt-file tolerance), the weighted draw (tiny-pool-still-
fires, statistical deprioritisation, uniform fallback), the env tunables,
the registry integration (pick_for_intent / pick_for_mood), and the WebUI
transparency surfaces (GET /primitives/recency + mood candidate_weights).

Everything runs offline with injected clocks/registries — no robot, no
randomness without a seeded RNG, no real /tmp paths (conftest redirects
REACHY_RECENCY_FILE per test).
"""

from __future__ import annotations

import json
import math
import random
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.expression import recency as R
from reachy_subconscious_expression_app.expression.primitives import (
    Primitive, PrimitiveRegistry,
)


class FakeClock:
    """Injectable, advanceable wall clock."""

    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


@pytest.fixture
def store(tmp_path):
    clock = FakeClock()
    s = R.RecencyStore(path=tmp_path / "recency.json", clock=clock)
    return s, clock


# ---- env tunables ----------------------------------------------------------

def test_defaults_when_env_unset(monkeypatch):
    monkeypatch.delenv(R.ENV_WINDOW, raising=False)
    monkeypatch.delenv(R.ENV_PENALTY, raising=False)
    monkeypatch.delenv(R.ENV_ENABLED, raising=False)
    assert R.window_s() == R.DEFAULT_WINDOW_S
    assert R.penalty() == R.DEFAULT_PENALTY
    assert R.enabled() is True


@pytest.mark.parametrize("garbage", ["", "abc", "-5", "0", "nan? no, text"])
def test_window_garbage_falls_back(monkeypatch, garbage):
    monkeypatch.setenv(R.ENV_WINDOW, garbage)
    assert R.window_s() == R.DEFAULT_WINDOW_S


@pytest.mark.parametrize("garbage", ["", "abc", "-0.2", "0", "1.5"])
def test_penalty_garbage_or_out_of_range_falls_back(monkeypatch, garbage):
    monkeypatch.setenv(R.ENV_PENALTY, garbage)
    assert R.penalty() == R.DEFAULT_PENALTY


def test_env_overrides_apply(monkeypatch):
    monkeypatch.setenv(R.ENV_WINDOW, "120")
    monkeypatch.setenv(R.ENV_PENALTY, "0.5")
    assert R.window_s() == 120.0
    assert R.penalty() == 0.5


@pytest.mark.parametrize("off", ["0", "false", "no", "OFF"])
def test_enabled_off_values(monkeypatch, off):
    monkeypatch.setenv(R.ENV_ENABLED, off)
    assert R.enabled() is False


def test_recency_file_env_override(monkeypatch, tmp_path):
    target = tmp_path / "custom.json"
    monkeypatch.setenv(R.ENV_FILE, str(target))
    assert R.recency_file() == target


# ---- decay math (injected clock) -------------------------------------------

def test_fresh_fire_cuts_weight_to_penalty(store):
    s, clock = store
    assert s.weight("yes1", kind="emotion") == 1.0
    s.record("yes1", "emotion")
    assert s.weight("yes1", kind="emotion") == pytest.approx(R.DEFAULT_PENALTY)


def test_load_halves_every_window(store, monkeypatch):
    s, clock = store
    monkeypatch.setenv(R.ENV_WINDOW, "600")
    s.record("yes1", "emotion")
    assert s.load("yes1", kind="emotion") == pytest.approx(1.0)
    clock.advance(600)
    assert s.load("yes1", kind="emotion") == pytest.approx(0.5)
    clock.advance(600)
    assert s.load("yes1", kind="emotion") == pytest.approx(0.25)


def test_repeated_fires_stack_load_and_crush_weight(store):
    s, clock = store
    for _ in range(3):
        s.record("yes1", "emotion")
    assert s.load("yes1", kind="emotion") == pytest.approx(3.0)
    assert s.weight("yes1", kind="emotion") == pytest.approx(
        R.DEFAULT_PENALTY ** 3)


def test_weight_recovers_monotonically_over_time(store):
    s, clock = store
    s.record("yes1", "emotion")
    s.record("yes1", "emotion")
    weights = []
    for _ in range(6):
        weights.append(s.weight("yes1", kind="emotion"))
        clock.advance(R.DEFAULT_WINDOW_S)
    assert weights == sorted(weights)          # strictly recovering
    assert weights[0] == pytest.approx(R.DEFAULT_PENALTY ** 2)
    assert weights[-1] > 0.9                    # ~fully recovered after 5 half-lives... 2*0.5^5 load
    clock.advance(50 * R.DEFAULT_WINDOW_S)
    assert s.weight("yes1", kind="emotion") == pytest.approx(1.0, abs=1e-6)


def test_future_timestamps_count_as_just_now(store):
    """Clock skew tolerance: a stamp 'from the future' never INFLATES load."""
    s, clock = store
    s.record("yes1", "emotion", now=clock.t + 10_000)
    assert s.load("yes1", kind="emotion") == pytest.approx(1.0)


def test_weight_never_reaches_zero(store, monkeypatch):
    s, clock = store
    monkeypatch.setenv(R.ENV_PENALTY, "0.01")
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        s.record("yes1", "emotion")
    w = s.weight("yes1", kind="emotion")
    assert w >= R.MIN_WEIGHT > 0.0


# ---- per-kind separation ----------------------------------------------------

def test_kinds_are_separated(store):
    s, clock = store
    s.record("dance1", "dance")
    assert s.weight("dance1", kind="dance") == pytest.approx(R.DEFAULT_PENALTY)
    # Same name under the OTHER kind is untouched.
    assert s.weight("dance1", kind="emotion") == 1.0
    # kind=None sums across kinds.
    s.record("dance1", "emotion")
    assert s.load("dance1") == pytest.approx(2.0)
    assert s.load("dance1", kind="dance") == pytest.approx(1.0)


def test_record_rejects_unknown_kind_and_empty_name(store, tmp_path):
    s, clock = store
    s.record("yes1", "posture")     # not a primitive kind
    s.record("", "emotion")
    assert not (tmp_path / "recency.json").exists()


# ---- ring buffer + pruning ---------------------------------------------------

def test_ring_buffer_caps_per_name(store, tmp_path):
    s, clock = store
    for _ in range(MAX := R.MAX_TIMESTAMPS_PER_NAME + 7):
        s.record("yes1", "emotion")
        clock.advance(1)
    data = json.loads((tmp_path / "recency.json").read_text())
    assert len(data["emotion"]["yes1"]) == R.MAX_TIMESTAMPS_PER_NAME


def test_aged_out_entries_are_pruned_on_record(store, tmp_path):
    s, clock = store
    s.record("old1", "emotion")
    clock.advance((R.PRUNE_AFTER_HALF_LIVES + 1) * R.DEFAULT_WINDOW_S)
    s.record("new1", "emotion")
    data = json.loads((tmp_path / "recency.json").read_text())
    assert "old1" not in data["emotion"]
    assert "new1" in data["emotion"]


# ---- persistence / atomicity --------------------------------------------------

def test_two_store_instances_share_the_file(tmp_path):
    clock = FakeClock()
    path = tmp_path / "recency.json"
    writer = R.RecencyStore(path=path, clock=clock)
    reader = R.RecencyStore(path=path, clock=clock)
    writer.record("yes1", "emotion")
    assert reader.weight("yes1", kind="emotion") == pytest.approx(
        R.DEFAULT_PENALTY)


def test_write_is_atomic_no_tmp_litter(store, tmp_path):
    s, clock = store
    for _ in range(5):
        s.record("yes1", "emotion")
    leftovers = [f for f in tmp_path.iterdir() if f.suffix == ".tmp"]
    assert leftovers == []
    # File parses as the documented shape.
    data = json.loads((tmp_path / "recency.json").read_text())
    assert set(data.keys()) == set(R.KINDS)


@pytest.mark.parametrize("garbage", [
    "", "not json", "[1,2,3]", '{"dance": "nope"}',
    '{"dance": {"x": "bad"}, "emotion": {}}',
    '{"dance": {"x": [1.0, "bad"]}}',
])
def test_corrupt_file_degrades_to_empty(tmp_path, garbage):
    path = tmp_path / "recency.json"
    path.write_text(garbage)
    s = R.RecencyStore(path=path, clock=FakeClock())
    assert s.weight("yes1", kind="emotion") == 1.0
    # record() on a corrupt file repairs it rather than raising.
    s.record("yes1", "emotion")
    assert s.weight("yes1", kind="emotion") == pytest.approx(R.DEFAULT_PENALTY)
    # The salvageable half of partly-corrupt data survives the rewrite path.
    data = json.loads(path.read_text())
    assert isinstance(data, dict) and "emotion" in data


def test_path_env_resolved_per_call(monkeypatch, tmp_path):
    """A store with path=None follows REACHY_RECENCY_FILE changes live."""
    s = R.RecencyStore(clock=FakeClock())
    a, b = tmp_path / "a.json", tmp_path / "b.json"
    monkeypatch.setenv(R.ENV_FILE, str(a))
    s.record("yes1", "emotion")
    monkeypatch.setenv(R.ENV_FILE, str(b))
    assert s.weight("yes1", kind="emotion") == 1.0   # b is empty
    assert a.exists() and not b.exists()


# ---- disabled mode -------------------------------------------------------------

def test_disabled_mode_noops_and_uniform_weights(store, tmp_path, monkeypatch):
    s, clock = store
    monkeypatch.setenv(R.ENV_ENABLED, "0")
    s.record("yes1", "emotion")
    assert not (tmp_path / "recency.json").exists()
    assert s.weight("yes1", kind="emotion") == 1.0
    assert s.weights(["a", "b"]) == [1.0, 1.0]
    # Re-enable: prior history (none) → still uniform; recording works again.
    monkeypatch.setenv(R.ENV_ENABLED, "1")
    s.record("yes1", "emotion")
    assert s.weight("yes1", kind="emotion") == pytest.approx(R.DEFAULT_PENALTY)


# ---- weighted draw ---------------------------------------------------------------

def test_weighted_choice_empty_returns_none(store):
    s, _ = store
    assert s.weighted_choice([]) is None


def test_tiny_pool_with_one_match_always_fires(store):
    s, clock = store
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        s.record("only1", "emotion")
    # Even maximally penalised, a pool of one fires every time.
    for _ in range(20):
        assert s.weighted_choice(["only1"]) == "only1"


def test_weighted_choice_deprioritises_recent(store):
    s, clock = store
    rng = random.Random(42)
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        s.record("hot1", "emotion")
    picks = [s.weighted_choice(["hot1", "cold1"], rng=rng) for _ in range(400)]
    hot = picks.count("hot1")
    # weight ratio is penalty**8 ≈ 1.5e-5 — hot should essentially never win,
    # but the assertion leaves room so this can't flake.
    assert hot < 20, f"hot1 picked {hot}/400 despite max recency penalty"
    assert picks.count("cold1") > 380


def test_weighted_choice_recent_still_possible_not_hard_excluded(store, monkeypatch):
    """NEVER hard-excludes: with a mild penalty the recent name still fires."""
    s, clock = store
    monkeypatch.setenv(R.ENV_PENALTY, "0.5")
    s.record("hot1", "emotion")
    rng = random.Random(7)
    picks = {s.weighted_choice(["hot1", "cold1"], rng=rng) for _ in range(200)}
    assert picks == {"hot1", "cold1"}


def test_module_level_weighted_pick(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    assert R.weighted_pick([]) is None
    assert R.weighted_pick(["a"]) == "a"
    R.record_fire("a", "emotion")
    rng = random.Random(3)
    picks = [R.weighted_pick(["a", "b"], rng=rng) for _ in range(100)]
    assert picks.count("b") > picks.count("a")


# ---- registry integration (pick_for_intent / pick_for_mood) ----------------------

def _registry_with(names_emotion: list[str], names_dance: list[str] = ()):
    return PrimitiveRegistry(
        dances={n: Primitive("dance", n, "", 3.0) for n in names_dance},
        emotions={n: Primitive("emotion", n, "", 2.0) for n in names_emotion},
    )


def test_pick_for_intent_deprioritises_recent(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    # ("greet", None) candidates: welcoming1, welcoming2, helpful1.
    reg = _registry_with(["welcoming1", "welcoming2", "helpful1"])
    store = R.default_store()
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        store.record("welcoming1", "emotion")
        store.record("welcoming2", "emotion")
    rng = random.Random(11)
    picks = [reg.pick_for_intent("greet", rng=rng) for _ in range(200)]
    assert picks.count("helpful1") > 180, picks.count("helpful1")
    # Membership contract unchanged: every pick is a real candidate.
    assert set(picks) <= {"welcoming1", "welcoming2", "helpful1"}


def test_pick_for_intent_single_candidate_still_fires(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    # ("decline", "terse") has exactly one candidate: no1.
    reg = _registry_with(["no1"])
    store = R.default_store()
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        store.record("no1", "emotion")
    for _ in range(10):
        assert reg.pick_for_intent("decline", "terse") == "no1"


def test_pick_for_intent_uniform_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    reg = _registry_with(["welcoming1", "welcoming2", "helpful1"])
    R.default_store().record("welcoming1", "emotion")
    monkeypatch.setenv(R.ENV_ENABLED, "0")
    rng = random.Random(5)
    picks = [reg.pick_for_intent("greet", rng=rng) for _ in range(300)]
    # All three appear with roughly uniform frequency.
    for name in ("welcoming1", "welcoming2", "helpful1"):
        assert 60 < picks.count(name) < 140, (name, picks.count(name))


def test_pick_for_mood_deprioritises_recent(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.expression.primitive_tags import MoodAxes, pool_for_mood
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    mood = MoodAxes(valence=0.8, arousal=0.6, engagement=0.9)
    pool = pool_for_mood(mood, top_n=3)
    assert len(pool) >= 2
    reg = _registry_with(pool)
    store = R.default_store()
    fresh = pool[-1]
    for name in pool[:-1]:
        for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
            store.record(name, "emotion")
    rng = random.Random(13)
    picks = [reg.pick_for_mood(mood, rng=rng) for _ in range(100)]
    assert picks.count(fresh) > 90, picks.count(fresh)


def test_pick_for_mood_pool_of_one_still_fires(monkeypatch, tmp_path):
    from reachy_subconscious_expression_app.expression.primitive_tags import MoodAxes, pool_for_mood
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    mood = MoodAxes(valence=0.8, arousal=0.6, engagement=0.9)
    only = pool_for_mood(mood, top_n=3)[0]
    reg = _registry_with([only])
    store = R.default_store()
    for _ in range(R.MAX_TIMESTAMPS_PER_NAME):
        store.record(only, "emotion")
    assert reg.pick_for_mood(mood) == only


def test_recency_failure_degrades_to_uniform_choice(monkeypatch, tmp_path):
    """A blown-up recency layer must never break a pick."""
    import reachy_subconscious_expression_app.expression.primitives as P

    def _boom():
        raise RuntimeError("store exploded")

    monkeypatch.setattr("reachy_subconscious_expression_app.expression.recency.default_store", _boom)
    reg = _registry_with(["welcoming1", "welcoming2", "helpful1"])
    pick = reg.pick_for_intent("greet", rng=random.Random(1))
    assert pick in {"welcoming1", "welcoming2", "helpful1"}


# ---- executor records what actually played ----------------------------------------

def test_executor_records_played_stage(monkeypatch, tmp_path):
    """execute_desire feeds the recency store for the stage it plays."""
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = _registry_with(["yes1"])

    class FakeReachy:
        def play_move(self, move):
            pass

    desire = MotionDesire(
        source="reaction", intent="acknowledge", prosody="warm",
        primitives=["yes1"], intensity=0.5, duration_hint_s=2.0,
        interruptible=True,
    )
    execute_desire(desire, FakeReachy(), reg,
                   motor_state_path=tmp_path / "motor-state.json")
    store = R.default_store()
    assert store.load("yes1", kind="emotion") > 0.0
    assert store.weight("yes1", kind="emotion") < 1.0


def test_executor_skips_record_on_motion_failure(monkeypatch, tmp_path):
    monkeypatch.setenv(R.ENV_FILE, str(tmp_path / "r.json"))
    from reachy_subconscious_expression_app.subconscious.motion_executor import (
        execute_desire,
    )
    from reachy_subconscious_expression_app.core.schema import MotionDesire

    reg = _registry_with(["yes1"])

    class ExplodingReachy:
        def play_move(self, move):
            raise RuntimeError("motor fault")

    desire = MotionDesire(
        source="reaction", intent="acknowledge", prosody="warm",
        primitives=["yes1"], intensity=0.5, duration_hint_s=2.0,
        interruptible=True,
    )
    execute_desire(desire, ExplodingReachy(), reg,
                   motor_state_path=tmp_path / "motor-state.json")
    assert R.default_store().load("yes1", kind="emotion") == 0.0


# ---- WebUI transparency --------------------------------------------------------------

@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


def test_recency_endpoint_empty_store(client):
    r = client.get("/primitives/recency")
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body.keys()) == {"enabled", "window_s", "penalty", "count", "entries"}
    assert body["enabled"] is True
    assert body["window_s"] == R.DEFAULT_WINDOW_S
    assert body["penalty"] == R.DEFAULT_PENALTY
    assert body["count"] == 0
    assert body["entries"] == []


def test_recency_endpoint_surfaces_decayed_weights(client):
    store = R.default_store()
    store.record("yes1", "emotion")
    store.record("dance1", "dance")
    store.record("dance1", "dance")
    r = client.get("/primitives/recency")
    body = r.json()
    assert body["count"] == 2
    by_name = {e["name"]: e for e in body["entries"]}
    assert by_name["yes1"]["kind"] == "emotion"
    assert by_name["yes1"]["fires"] == 1
    assert by_name["yes1"]["weight"] == pytest.approx(R.DEFAULT_PENALTY, abs=1e-4)
    assert by_name["dance1"]["fires"] == 2
    assert by_name["dance1"]["weight"] == pytest.approx(
        R.DEFAULT_PENALTY ** 2, abs=1e-4)
    # Sorted most-penalised first.
    assert body["entries"][0]["name"] == "dance1"
    # Read-only: the GET did not mutate the store.
    assert store.load("yes1", kind="emotion") == pytest.approx(1.0, abs=0.01)


def test_recency_endpoint_is_get_only(client):
    assert client.post("/primitives/recency").status_code == 405


def test_state_mood_carries_candidate_weights(client):
    R.default_store().record("yes1", "emotion")
    r = client.get("/state")
    assert r.status_code == 200
    mood = r.json()["mood"]
    assert "candidate_weights" in mood
    assert len(mood["candidate_weights"]) == len(mood["candidate_primitives"])
    assert all(isinstance(w, (int, float)) and w > 0
               for w in mood["candidate_weights"])
    weights = dict(zip(mood["candidate_primitives"], mood["candidate_weights"]))
    if "yes1" in weights:   # baseline mood pool includes calm/joy names
        assert weights["yes1"] < 1.0


def test_signals_snapshot_mood_block_carries_candidate_weights():
    from reachy_subconscious_expression_app.webui.state_source import (
        signals_snapshot,
    )
    snap = signals_snapshot()
    mood = snap.get("mood")
    assert mood is not None
    assert len(mood["candidate_weights"]) == len(mood["candidate_primitives"])
