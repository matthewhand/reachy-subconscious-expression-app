"""Issue #71: cost-guard POLICY for OpenAI Realtime (pure, fake clock).

Config clamps, model allow-list, the daily ledger, the one-shot arm, and
the authorise/release session gate. Nothing here touches the network.
"""

from __future__ import annotations

import json

import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setenv("REACHY_RT_LEDGER_FILE", str(tmp_path / "budget.json"))
    monkeypatch.setenv("REACHY_RT_ARM_FILE", str(tmp_path / "arm.json"))
    for k in ("REACHY_RT_ENABLED", "REACHY_RT_MAX_S", "REACHY_RT_DAILY_S",
              "REACHY_RT_DAILY_USD", "REACHY_RT_IDLE_S", "REACHY_RT_MAX_OUTPUT_TOKENS"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("REACHY_OPENAI_REALTIME_KEY", "sk-test-realtime")
    rg._reset_for_tests()
    yield tmp_path
    rg._reset_for_tests()


# ------------------------------------------------------------------ config
def test_disabled_by_default():
    cfg = rg.GuardConfig.from_env({})
    assert cfg.enabled is False


@pytest.mark.parametrize("val", ["1", "true", "on", "yes", "TRUE"])
def test_enable_flag_spellings(val):
    assert rg.GuardConfig.from_env({"REACHY_RT_ENABLED": val}).enabled is True


def test_defaults_match_owner_caps():
    cfg = rg.GuardConfig.from_env({"REACHY_RT_ENABLED": "1"})
    assert cfg.max_session_s == 60
    assert cfg.daily_s == 120
    assert cfg.daily_usd == pytest.approx(0.20)
    assert cfg.idle_s == 15
    assert 0 < cfg.max_output_tokens <= rg.HARD_MAX_OUTPUT_TOKENS


def test_env_can_only_lower_caps_never_raise():
    cfg = rg.GuardConfig.from_env({
        "REACHY_RT_ENABLED": "1", "REACHY_RT_MAX_S": "600", "REACHY_RT_DAILY_S": "99999",
        "REACHY_RT_DAILY_USD": "50", "REACHY_RT_IDLE_S": "300",
        "REACHY_RT_MAX_OUTPUT_TOKENS": "100000"})
    assert cfg.max_session_s == 60
    assert cfg.daily_s == 120
    assert cfg.daily_usd == pytest.approx(0.20)
    assert cfg.idle_s == 15
    assert cfg.max_output_tokens == rg.HARD_MAX_OUTPUT_TOKENS
    low = rg.GuardConfig.from_env({"REACHY_RT_ENABLED": "1", "REACHY_RT_MAX_S": "20",
                                   "REACHY_RT_DAILY_USD": "0.05"})
    assert low.max_session_s == 20
    assert low.daily_usd == pytest.approx(0.05)


def test_garbage_env_falls_back_to_defaults():
    cfg = rg.GuardConfig.from_env({"REACHY_RT_ENABLED": "1", "REACHY_RT_MAX_S": "lots",
                                   "REACHY_RT_DAILY_USD": "-3"})
    assert cfg.max_session_s == 60
    assert cfg.daily_usd == pytest.approx(0.20)


# ------------------------------------------------------------------ model
@pytest.mark.parametrize("asked", [None, "", "gpt-realtime-2", "gpt-realtime", "gpt-4o-realtime-preview"])
def test_model_forced_to_mini(asked):
    assert rg.resolve_model(asked) == "gpt-realtime-mini"


def test_mini_passes_through():
    assert rg.resolve_model("gpt-realtime-mini") == "gpt-realtime-mini"


# ------------------------------------------------------------------ cost
def test_cost_estimate_uses_mini_prices():
    usage = {"input_token_details": {"audio_tokens": 1_000_000, "text_tokens": 0,
                                     "cached_tokens_details": {"audio_tokens": 0, "text_tokens": 0}},
             "output_token_details": {"audio_tokens": 1_000_000, "text_tokens": 0}}
    assert rg.estimate_cost(usage) == pytest.approx(10.0 + 20.0)


def test_cost_estimate_cached_audio_is_cheap_and_objects_work():
    class NS:
        def __init__(self, **kw):
            self.__dict__.update(kw)
    usage = NS(input_token_details=NS(audio_tokens=1_000_000, text_tokens=1_000_000,
                                      cached_tokens_details=NS(audio_tokens=1_000_000, text_tokens=0)),
               output_token_details=NS(audio_tokens=0, text_tokens=1_000_000))
    # all audio cached: 0.30; text in 0.60; text out 2.40
    assert rg.estimate_cost(usage) == pytest.approx(0.30 + 0.60 + 2.40)


def test_cost_estimate_tolerates_missing_usage():
    assert rg.estimate_cost(None) == 0.0
    assert rg.estimate_cost({}) == 0.0


# ------------------------------------------------------------------ arm
def test_arm_is_one_shot_and_expires(paths):
    clk = Clock()
    assert rg.arm_status(clock=clk) is None
    rec = rg.arm(source="webui", clock=clk)
    assert rec["source"] == "webui"
    assert rg.arm_status(clock=clk)["expires_at"] == pytest.approx(clk.t + rg.ARM_TTL_S)
    assert rg.consume_arm(clock=clk) is True
    assert rg.consume_arm(clock=clk) is False
    rg.arm(source="voice", clock=clk)
    clk.t += rg.ARM_TTL_S + 1
    assert rg.arm_status(clock=clk) is None
    assert rg.consume_arm(clock=clk) is False


def test_disarm(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    rg.disarm()
    assert rg.arm_status(clock=clk) is None


def test_corrupt_arm_file_means_not_armed(paths):
    (paths / "arm.json").write_text("{nope")
    assert rg.arm_status() is None


# ------------------------------------------------------------------ ledger
def test_ledger_rolls_over_per_local_day(paths):
    clk = Clock()
    led = rg.Ledger(clock=clk)
    led.charge(seconds=30, usd=0.01)
    day = led.today()
    assert day["seconds"] == 30 and day["usd"] == pytest.approx(0.01) and day["sessions"] == 1
    clk.t += 86400 * 2
    assert led.today()["seconds"] == 0
    doc = json.loads((paths / "budget.json").read_text())
    assert isinstance(doc, dict)


def test_ledger_corrupt_file_is_treated_as_spent(paths):
    (paths / "budget.json").write_text("garbage")
    led = rg.Ledger(clock=Clock())
    cfg = rg.GuardConfig.from_env({"REACHY_RT_ENABLED": "1"})
    s, usd = led.remaining(cfg)
    assert s == 0 and usd == 0


# ------------------------------------------------------------------ gate
def _auth(clk, **kw):
    cfg = kw.pop("cfg", rg.GuardConfig.from_env({"REACHY_RT_ENABLED": "1"}))
    return rg.authorize(cfg=cfg, locked=kw.pop("locked", False),
                        estopped=kw.pop("estopped", False), clock=clk, **kw)


def test_refused_when_disabled_even_if_armed(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = rg.authorize(cfg=rg.GuardConfig.from_env({}), locked=False, estopped=False, clock=clk)
    assert not d.ok and d.reason == "disabled"
    assert rg.arm_status(clock=clk) is not None  # not consumed by a refusal


def test_refused_when_not_armed(paths):
    d = _auth(Clock())
    assert not d.ok and d.reason == "not_armed"


@pytest.mark.parametrize("kw,reason", [({"locked": True}, "sleep_locked"),
                                       ({"estopped": True}, "estopped")])
def test_refused_while_locked_or_estopped(paths, kw, reason):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk, **kw)
    assert not d.ok and d.reason == reason


def test_refused_without_realtime_key(paths, monkeypatch):
    monkeypatch.delenv("REACHY_OPENAI_REALTIME_KEY")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-litellm")  # must NOT count
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    assert not d.ok and d.reason == "no_key"


def test_authorize_consumes_arm_and_reserves_seconds(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    assert d.ok, d.reason
    assert d.ticket.model == "gpt-realtime-mini"
    assert d.ticket.limit_s == 60
    assert rg.arm_status(clock=clk) is None
    assert rg.Ledger(clock=clk).today()["seconds"] == 60  # reserved up front
    assert rg.active_ticket() is d.ticket


def test_single_session(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    assert _auth(clk).ok
    rg.arm(source="webui", clock=clk)
    d2 = _auth(clk)
    assert not d2.ok and d2.reason == "busy"


def test_release_settles_actual_seconds_and_usd(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    rg.release(d.ticket, used_s=12.4, usd=0.003)
    day = rg.Ledger(clock=clk).today()
    assert day["seconds"] == pytest.approx(12.4)
    assert day["usd"] == pytest.approx(0.003)
    assert day["sessions"] == 1
    assert rg.active_ticket() is None
    rg.release(d.ticket, used_s=50, usd=1)  # idempotent
    assert rg.Ledger(clock=clk).today()["seconds"] == pytest.approx(12.4)


def test_release_never_charges_more_than_wall_clock_cap(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    rg.release(d.ticket, used_s=75, usd=0.0)  # backstop path ran long
    assert rg.Ledger(clock=clk).today()["seconds"] == pytest.approx(75)


def test_daily_seconds_budget_shrinks_then_refuses(paths):
    clk = Clock()
    for _ in range(2):
        rg.arm(source="webui", clock=clk)
        d = _auth(clk)
        assert d.ok and d.ticket.limit_s == 60
        rg.release(d.ticket, used_s=55, usd=0.01)
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)  # 10 s left -> allowed but limited to 10 s
    assert d.ok and d.ticket.limit_s == pytest.approx(10)
    rg.release(d.ticket, used_s=10, usd=0.0)
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    assert not d.ok and d.reason == "daily_seconds_spent"
    clk.t += 86400  # next day resets
    rg.arm(source="webui", clock=clk)
    assert _auth(clk).ok


def test_daily_usd_budget_refuses(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    rg.release(d.ticket, used_s=5, usd=0.20)
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    assert not d.ok and d.reason == "daily_usd_spent"


def test_ticket_carries_remaining_usd(paths):
    clk = Clock()
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    rg.release(d.ticket, used_s=5, usd=0.15)
    rg.arm(source="webui", clock=clk)
    d = _auth(clk)
    assert d.ok and d.ticket.usd_budget == pytest.approx(0.05)


def test_status_snapshot_has_no_secret(paths):
    clk = Clock()
    snap = rg.status(clock=clk)
    assert snap["enabled"] is False
    assert snap["model"] == "gpt-realtime-mini"
    assert snap["key_present"] is True
    assert "sk-test-realtime" not in json.dumps(snap)
    assert snap["remaining_s"] == 120


# ------------------------------------------------------------------ wake override
def test_wants_realtime_chat_only_when_enabled_armed_and_openai_pipeline(paths, monkeypatch, tmp_path):
    pf = tmp_path / "pipes.json"
    pf.write_text(json.dumps({"hey_mycroft": {"conversation": "openai"}}))
    monkeypatch.setenv("REACHY_WAKE_PIPELINE_FILE", str(pf))
    clk = Clock()
    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is False  # disabled
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is False  # not armed
    rg.arm(source="webui", clock=clk)
    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is True
    assert rg.wants_realtime_chat("okay_nabu", clock=clk) is False


# ------------------------------------------------------------------ chat handoff
def test_handoff_pending_is_one_shot(paths):
    assert rg.handoff_pending() is False
    rg.request_handoff()
    assert rg.handoff_pending() is True
    assert rg.consume_handoff() is True
    assert rg.handoff_pending() is False
    assert rg.consume_handoff() is False


def test_reset_for_tests_clears_handoff(paths):
    rg.request_handoff()
    rg._reset_for_tests()
    assert rg.handoff_pending() is False
