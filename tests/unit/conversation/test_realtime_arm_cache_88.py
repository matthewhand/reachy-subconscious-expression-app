"""Issue #88 — cache realtime-arm status + env guard config.

The wake-word hot loop was re-parsing ``GuardConfig.from_env`` and
re-opening the (usually missing) arm file once per model per audio
block. Cache the file read with a short TTL, invalidate on in-process
arm/disarm, and parse env-derived caps once until the env values change.

Nothing here authorises or opens an OpenAI session.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.conversation import realtime_guard as rg

SIX_MODELS = (
    "okay_nabu",
    "hey_mycroft",
    "okay_computer",
    "hey_home_assistant",
    "choo_choo_homie",
    "alexa",
)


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


def _count_arm_reads(monkeypatch, arm: Path) -> dict[str, int]:
    hits = {"n": 0}
    real = Path.read_text
    target = arm.name

    def counting(self, *a, **k):
        if self.name == target:
            hits["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "read_text", counting)
    return hits


def _ttl() -> float:
    return float(getattr(rg, "ARM_STATUS_CACHE_TTL_S", 0.5))


def test_arm_status_reuses_file_read_within_ttl(paths, monkeypatch):
    clk = Clock()
    hits = _count_arm_reads(monkeypatch, paths / "arm.json")
    assert rg.arm_status(clock=clk) is None
    assert rg.arm_status(clock=clk) is None
    assert rg.arm_status(clock=clk) is None
    assert hits["n"] == 1


def test_arm_status_rereads_after_ttl(paths, monkeypatch):
    clk = Clock()
    hits = _count_arm_reads(monkeypatch, paths / "arm.json")
    assert rg.arm_status(clock=clk) is None
    clk.t += _ttl() + 0.01
    assert rg.arm_status(clock=clk) is None
    assert hits["n"] == 2


def test_in_process_arm_and_disarm_are_visible_immediately(paths, monkeypatch):
    clk = Clock()
    hits = _count_arm_reads(monkeypatch, paths / "arm.json")
    assert rg.arm_status(clock=clk) is None
    rg.arm(source="webui", clock=clk)
    assert rg.arm_status(clock=clk) is not None
    rg.disarm()
    assert rg.arm_status(clock=clk) is None
    # arm() writes; disarm() unlinks. Subsequent status must not stay stale.
    assert hits["n"] <= 2


def test_external_arm_file_is_visible_within_one_second(paths):
    """A write from another process must take effect within the 1 s cap."""
    clk = Clock()
    assert rg.arm_status(clock=clk) is None
    rec = {
        "source": "webui",
        "armed_at": clk.t,
        "expires_at": clk.t + rg.ARM_TTL_S,
        "id": "external0001",
    }
    (paths / "arm.json").write_text(json.dumps(rec), encoding="utf-8")
    clk.t += 1.0
    assert rg.arm_status(clock=clk) is not None
    (paths / "arm.json").unlink()
    clk.t += 1.0
    assert rg.arm_status(clock=clk) is None


def test_wants_realtime_chat_uses_cached_arm_status(
        paths, monkeypatch, tmp_path):
    pf = tmp_path / "pipes.json"
    pf.write_text(json.dumps({"hey_mycroft": {"conversation": "openai"}}))
    monkeypatch.setenv("REACHY_WAKE_PIPELINE_FILE", str(pf))
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    clk = Clock()
    hits = _count_arm_reads(monkeypatch, paths / "arm.json")

    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is False
    assert rg.wants_realtime_chat("okay_nabu", clock=clk) is False
    rg.arm(source="webui", clock=clk)
    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is True
    assert rg.wants_realtime_chat("hey_mycroft", clock=clk) is True
    assert rg.wants_realtime_chat("okay_nabu", clock=clk) is False
    # Unarmed reads share one open; in-process arm invalidates without
    # requiring a re-open per subsequent wants_realtime_chat call.
    assert hits["n"] <= 2


def test_guard_config_from_env_parses_once_until_env_changes(monkeypatch):
    monkeypatch.delenv("REACHY_RT_ENABLED", raising=False)
    monkeypatch.delenv("REACHY_RT_MAX_S", raising=False)
    rg._reset_for_tests()
    n = {"n": 0}
    real = rg._num

    def counting(*a, **k):
        n["n"] += 1
        return real(*a, **k)

    monkeypatch.setattr(rg, "_num", counting)
    for _ in range(30):
        assert rg.GuardConfig.from_env().enabled is False
    assert n["n"] == 5  # one parse of the five numeric caps
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.setenv("REACHY_RT_MAX_S", "20")
    cfg = rg.GuardConfig.from_env()
    assert cfg.enabled is True
    assert cfg.max_session_s == 20
    assert n["n"] == 10  # re-parse after env change


def test_explicit_env_mapping_does_not_poison_os_cache(monkeypatch):
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    rg._reset_for_tests()
    assert rg.GuardConfig.from_env({}).enabled is False
    assert rg.GuardConfig.from_env().enabled is True


def test_n_blocks_by_six_models_open_arm_file_once_per_ttl_window(
        paths, monkeypatch):
    """N blocks × 6 models must not open the arm file N×6 times."""
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    clk = Clock()
    hits = _count_arm_reads(monkeypatch, paths / "arm.json")
    n_blocks = 60
    for _ in range(n_blocks):
        for name in SIX_MODELS:
            rg.wants_realtime_chat(name, clock=clk)
    # One TTL window (clock did not move) → one open, not 360.
    assert hits["n"] <= 2
    assert hits["n"] < n_blocks  # and nowhere near N, let alone N×6


def test_per_block_overhead_drops_vs_uncached_hot_path(
        tmp_path, monkeypatch):
    """Micro-benchmark: enabled + missing arm file, 6 models / block.

    Master (2026-10-20, this workspace): 400 blocks took ~125 µs/block
    with 6 ``state_dir`` mkdirs and 6 arm-file opens per block. After
    the cache, filesystem work collapses to O(1) per TTL window and the
    per-block time must drop. Never opens an OpenAI session.
    """
    monkeypatch.setenv("REACHY_RT_ENABLED", "1")
    monkeypatch.delenv("REACHY_RT_ARM_FILE", raising=False)
    monkeypatch.delenv("REACHY_RT_LEDGER_FILE", raising=False)
    rg._reset_for_tests()
    reset_state = getattr(
        __import__(
            "reachy_subconscious_expression_app.core.state_paths",
            fromlist=["_reset_for_tests"],
        ),
        "_reset_for_tests",
        None,
    )
    if reset_state is not None:
        reset_state()

    mkdirs = {"n": 0}
    reads = {"n": 0}
    real_mkdir = Path.mkdir
    real_read = Path.read_text

    def counting_mkdir(self, *a, **k):
        mkdirs["n"] += 1
        return real_mkdir(self, *a, **k)

    def counting_read(self, *a, **k):
        if self.name == "realtime-arm.json":
            reads["n"] += 1
        return real_read(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", counting_mkdir)
    monkeypatch.setattr(Path, "read_text", counting_read)

    n_blocks = 200
    t0 = time.perf_counter()
    for _ in range(n_blocks):
        for name in SIX_MODELS:
            rg.wants_realtime_chat(name)
    elapsed = time.perf_counter() - t0
    per_block_us = elapsed / n_blocks * 1e6
    # Issue #88 success: O(1) mkdir + O(1) arm-file open across the run
    # (one TTL window; this loop is milliseconds).
    # First resolve may mkdir XDG home + ``reachy`` (parents=True).
    # Master did 6 mkdirs + 6 arm opens *per block* (~1200 each here).
    assert mkdirs["n"] <= 5, mkdirs["n"]
    assert reads["n"] <= 2, reads["n"]
    # Filesystem counts are the contract. Time is informational: master
    # was ~125 µs/block (6 models × mkdir+open) on this host; the
    # listener now does one cached snapshot (~9 µs/block). Keep a loose
    # cap so a slow CI box cannot flake.
    assert per_block_us < 500.0, f"per-block overhead still high: {per_block_us:.1f} µs"
    print(
        f"issue88_bench per_block_us={per_block_us:.1f} "
        f"mkdirs={mkdirs['n']} arm_reads={reads['n']} blocks={n_blocks}"
    )
