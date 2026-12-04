"""Adversarial source-only tests; Fake never contacts robot/audio/OS services."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone

import pytest

from reachy_subconscious_expression_app.e2e_acceptance import harness as h


SHA = "e87ca06fb026796e8b4e8490da6a996d2fd6c4a2"


def legacy():
    names = (
        "1_wake", "2_connect", "3_q1_paris", "4_q2_blue_after_8s",
        "5_hold_no_drop", "6_close_clean",
    )
    return {"stages": {n: {"ok": True, "secs": 1.0} for n in names},
            "all_pass": True, "tag": "SYNTHETIC_NOT_HARDWARE"}


class Fake:
    synthetic_evidence_only = True

    def __init__(self):
        self.events = []
        self.changes = {}
        self.errors = {}
        self.result = legacy()
        self.now = datetime.now(timezone.utc)

    def sample(self, name, data):
        self.events.append(name)
        if name in self.errors:
            raise self.errors[name]
        facts = {"observed_at": self.now.isoformat(), **data}
        facts.update(self.changes.get(name, {}))
        return facts

    def quiet_preflight(self):
        return self.sample("quiet_preflight", {
            "operator_approved": True, "approved_operating_window": True,
            "motors_off": True, "antennas_off": True, "wake_armed": True,
            "injection_off": True, "speaking": False, "chat_active": False,
            "audio_player_active": False, "guardian_state": "SLEEPING",
            "observed_head": SHA, "quiet_seconds": 120, "aplay_count": 0,
        })

    def silent_mute(self):
        return self.sample("silent_mute", {
            "watchdog_alive": True, "volume_pct": 0, "pcm_pct": 0,
            "previous_volume_pct": 60, "previous_pcm_pct": 20,
        })

    def injection_on(self):
        return self.sample("injection_on", {
            "injection_enabled": True, "guardian_restarted": True,
            "webui_restarted": True, "watchdog_alive": True, "pcm_pct": 0,
        })

    def legacy_six(self):
        self.events.append("legacy_six")
        if "legacy_six" in self.errors:
            raise self.errors["legacy_six"]
        return deepcopy(self.result)

    def post_close_and_sleep(self):
        return self.sample("post_close_and_sleep", {
            "motors_off": True, "antennas_off": True, "wake_armed": True,
            "transport_closed": True, "mic_sender_stopped": True,
            "conv_thread_stopped": True, "guardian_state": "SLEEPING",
            "observed_head": SHA, "injection_enabled": True,
            "speaking": False, "chat_active": False,
            "audio_player_active": False,
        })

    def volume_restore(self):
        return self.sample("volume_restore", {
            "watchdog_stopped": True, "volume_restore_verified": True,
            "volume_pct": 60, "target_pcm_pct": 20, "pcm_pct": 20,
            "speaking": False, "audio_player_active": False,
        })

    def injection_off(self):
        return self.sample("injection_off", {
            "injection_off": True, "guardian_restarted": True,
            "webui_restarted": True, "test_mic_env_removed": True,
            "test_mic_process_active": False, "observed_head": SHA,
        })


def run(fake):
    return h.run_synthetic(fake, expected_head=SHA, run_id="synthetic-001")


def test_all_11_gates_including_real_cleanup_order_are_recorded():
    f = Fake()
    result = run(f)
    assert result.mode == "synthetic"
    assert len(result.stages) == 11
    assert tuple(s.name for s in result.stages) == h.STAGES
    assert all(s.status == "passed" for s in result.stages)
    assert result.all_pass and result.legacy_sha256
    assert result.cleanup_order == ("volume_restore", "injection_off")
    assert f.events == [
        "quiet_preflight", "silent_mute", "injection_on", "legacy_six",
        "post_close_and_sleep", "volume_restore", "injection_off",
    ]
    assert result.as_json_data()["stages"][10]["name"] == h.STAGES[10]
    assert not h.check_three_consecutive([result, result, result])


@pytest.mark.parametrize("key,value", [
    ("operator_approved", False),
    ("approved_operating_window", None),
    ("guardian_state", "AWAKE"),
    ("observed_head", "0" * 40),
    ("motors_off", False),
    ("antennas_off", False),
    ("wake_armed", False),
    ("injection_off", False),
    ("speaking", True),
    ("chat_active", True),
    ("audio_player_active", True),
    ("quiet_seconds", 119.999),
    ("quiet_seconds", True),
    ("aplay_count", 1),
    ("aplay_count", False),
    ("observed_at", "2001-01-01T00:00:00Z"),
    ("observed_at", "2026-11-04"),
])
def test_unsafe_preflight_prevents_all_mutations(key, value):
    f = Fake()
    f.changes["quiet_preflight"] = {key: value}
    r = run(f)
    assert not r.all_pass
    assert r.stages[0].status == "failed"
    assert f.events == ["quiet_preflight"]
    assert r.cleanup_order == ()
    assert all(x.status == "not_run" for x in r.stages[1:])


def test_live_backend_is_rejected_before_any_callback():
    f = Fake()
    f.synthetic_evidence_only = False
    with pytest.raises(PermissionError):
        run(f)
    assert f.events == []


@pytest.mark.parametrize("sha,run_id", [
    ("short", "safe"), ("A" * 40, "safe"),
    (SHA, "../bad"), (SHA, ""), (SHA, "bad id"),
])
def test_invalid_identifiers_are_rejected_without_mutation(sha, run_id):
    f = Fake()
    with pytest.raises(ValueError):
        h.run_synthetic(f, expected_head=sha, run_id=run_id)
    assert f.events == []


@pytest.mark.parametrize("key,value", [
    ("watchdog_alive", False), ("volume_pct", 1),
    ("pcm_pct", 20), ("previous_volume_pct", 101),
    ("previous_pcm_pct", -1), ("previous_volume_pct", float("nan")),
])
def test_mute_verification_failure_restores_and_never_injects(key, value):
    f = Fake()
    f.changes["silent_mute"] = {key: value}
    report = run(f)
    assert not report.all_pass
    assert f.events == ["quiet_preflight", "silent_mute", "volume_restore"]
    assert report.stages[1].status == "failed"
    assert report.stages[10].status == "failed"  # Original volume unverified.
    assert report.stages[10].reason == "invalid, incomplete or stale evidence"
    assert report.stages[2].status == "not_run"


def test_partial_mute_exception_still_attempts_restore():
    f = Fake()
    f.errors["silent_mute"] = RuntimeError("a private URL should not leak")
    report = run(f)
    assert not report.all_pass
    assert f.events[-1] == "volume_restore"
    assert "private URL" not in str(report.as_json_data())
    assert report.stages[1].reason == "probe-error:RuntimeError"


@pytest.mark.parametrize("key,value", [
    ("injection_enabled", False), ("guardian_restarted", False),
    ("webui_restarted", False), ("watchdog_alive", False),
    ("pcm_pct", 70), ("observed_at", "1999-01-01T00:00:00Z"),
])
def test_failed_injection_on_restores_first_and_attempts_injection_off(key, value):
    f = Fake()
    f.changes["injection_on"] = {key: value}
    report = run(f)
    assert not report.all_pass
    assert f.events[-2:] == ["volume_restore", "injection_off"]
    assert report.cleanup_order == ("volume_restore", "injection_off")
    assert report.stages[3].status == "not_run"


def test_injection_start_exception_cannot_skip_either_cleanup():
    f = Fake()
    f.errors["injection_on"] = RuntimeError("partially restarted")
    report = run(f)
    assert report.stages[2].status == "failed"
    assert f.events[-2:] == ["volume_restore", "injection_off"]
    assert not report.all_pass


@pytest.mark.parametrize("modify", [
    lambda d: d.pop("stages"),
    lambda d: d["stages"].pop("1_wake"),
    lambda d: d["stages"].update({"7_bogus": {"ok": True, "secs": 1}}),
    lambda d: d["stages"]["1_wake"].update({"ok": "true"}),
    lambda d: d["stages"]["2_connect"].update({"secs": float("inf")}),
    lambda d: d["stages"]["3_q1_paris"].update({"secs": -1}),
    lambda d: d["stages"]["4_q2_blue_after_8s"].update({"secs": True}),
    lambda d: d["stages"].update({"4_q2_blue_after_5000s":
                                 d["stages"].pop("4_q2_blue_after_8s")}),
    lambda d: d.update({"all_pass": False}),
    lambda d: d.update({"all_pass": "true"}),
])
def test_corrupted_six_stage_report_is_never_accepted(modify):
    f = Fake()
    modify(f.result)
    report = run(f)
    assert report.stages[3].status == "failed"
    assert not report.all_pass
    assert f.events[-2:] == ["volume_restore", "injection_off"]


@pytest.mark.parametrize("stage_name", [
    "1_wake", "2_connect", "3_q1_paris", "4_q2_blue_after_8s",
    "5_hold_no_drop",
])
def test_any_failed_legacy_stage_halts_future_stages_and_runs_cleanup(stage_name):
    f = Fake()
    f.result["stages"][stage_name]["ok"] = False
    f.result["all_pass"] = False
    result = run(f)
    assert not result.all_pass
    assert result.cleanup_order == ("volume_restore", "injection_off")
    assert f.events[-2:] == ["volume_restore", "injection_off"]
    assert any(stage.status == "failed" for stage in result.stages[3:8])
    assert result.stages[8].status == "not_run"


@pytest.mark.parametrize("key,value", [
    ("guardian_state", "AWAKE"), ("observed_head", "f" * 40),
    ("motors_off", False), ("antennas_off", False),
    ("wake_armed", False), ("transport_closed", False),
    ("mic_sender_stopped", False), ("conv_thread_stopped", False),
    ("injection_enabled", False), ("speaking", True),
    ("chat_active", True), ("audio_player_active", True),
])
def test_post_close_requires_true_guardian_motor_and_transport_proofs(key, value):
    f = Fake()
    f.changes["post_close_and_sleep"] = {key: value}
    report = run(f)
    assert not report.all_pass
    assert report.stages[8].status == "failed"
    assert f.events[-2:] == ["volume_restore", "injection_off"]


def test_legacy_close_success_is_not_sufficient_for_sleep_verification():
    f = Fake()
    f.changes["post_close_and_sleep"] = {"observed_at": None}
    report = run(f)
    assert report.legacy_sha256 is not None
    assert not report.all_pass
    assert report.stages[8].status == "failed"


def test_legacy_close_failure_rejects_all_pass_even_if_guardian_says_sleeping():
    f = Fake()
    f.result["stages"]["6_close_clean"]["ok"] = False
    f.result["all_pass"] = False
    report = run(f)
    assert report.stages[8].status == "failed"
    assert not report.all_pass


@pytest.mark.parametrize("name,field,value", [
    ("volume_restore", "watchdog_stopped", False),
    ("volume_restore", "volume_restore_verified", False),
    ("volume_restore", "volume_pct", 62),
    ("volume_restore", "pcm_pct", 90),
    ("volume_restore", "target_pcm_pct", 90),
    ("volume_restore", "speaking", True),
    ("volume_restore", "observed_at", "2000-01-01T00:00:00Z"),
    ("injection_off", "injection_off", False),
    ("injection_off", "guardian_restarted", False),
    ("injection_off", "webui_restarted", False),
    ("injection_off", "test_mic_env_removed", False),
    ("injection_off", "test_mic_process_active", True),
    ("injection_off", "observed_head", "1" * 40),
])
def test_cleanup_invariants_fail_closed_without_erasing_other_cleanup(name, field, value):
    f = Fake()
    f.changes[name] = {field: value}
    report = run(f)
    assert not report.all_pass
    assert report.cleanup_order == ("volume_restore", "injection_off")
    assert f.events[-2:] == ["volume_restore", "injection_off"]
    assert (report.stages[10 if name == "volume_restore" else 9].status
            == "failed")


@pytest.mark.parametrize("name", ["volume_restore", "injection_off"])
def test_cleanup_exception_is_recorded_and_does_not_skip_other_cleanup(name):
    f = Fake()
    f.errors[name] = OSError("PRIVATE_INFORMATION_DO_NOT_LOG")
    report = run(f)
    assert not report.all_pass
    assert f.events[-2:] == ["volume_restore", "injection_off"]
    assert "PRIVATE_INFORMATION_DO_NOT_LOG" not in str(report.as_json_data())


def test_both_cleanup_exceptions_still_attempt_all_cleanup_paths():
    f = Fake()
    f.errors["volume_restore"] = ValueError("failed")
    f.errors["injection_off"] = ValueError("failed")
    report = run(f)
    assert report.stages[9].status == "failed"
    assert report.stages[10].status == "failed"
    assert f.events[-2:] == ["volume_restore", "injection_off"]


def test_stage_age_rejects_clock_skew_and_naive_datetime():
    f = Fake()
    f.changes["quiet_preflight"] = {
        "observed_at": (f.now + timedelta(seconds=20)).isoformat(),
    }
    assert not run(f).all_pass
    other = Fake()
    other.changes["quiet_preflight"] = {"observed_at": "2026-11-04T12:00:00"}
    assert not run(other).all_pass


def test_legacy_six_stages_cannot_pass_if_final_guardian_probe_missing():
    f = Fake()
    f.errors["post_close_and_sleep"] = RuntimeError("no sensor")
    result = run(f)
    assert result.stages[3].status == "passed"
    assert result.stages[8].status == "failed"
    assert not result.all_pass


def test_simulated_history_never_satisfies_three_consecutive_hardware_runs():
    reports = []
    for i in range(3):
        reports.append(h.run_synthetic(Fake(), expected_head=SHA,
                                       run_id=f"synthetic-{i}"))
    assert all(r.all_pass for r in reports)
    assert not h.check_three_consecutive(reports)


def test_no_callback_invoked_on_import_and_stage_names_are_fixed():
    assert len(h.STAGES) == len(set(h.STAGES)) == 11
    assert h.STAGES[0].startswith("01_")
    assert h.STAGES[-1].startswith("11_")
    assert "hardware" not in h.run_synthetic(Fake(),
                   expected_head=SHA, run_id="import-test").mode


def test_successful_restore_does_not_override_six_stage_failure():
    f = Fake()
    f.result["stages"]["1_wake"]["ok"] = False
    f.result["all_pass"] = False
    report = run(f)
    assert report.stages[10].status == "passed"
    assert report.stages[9].status == "passed"
    assert not report.all_pass


@pytest.mark.parametrize("stage,fields", [
    ("silent_mute", {"volume_pct": False}),
    ("silent_mute", {"pcm_pct": False}),
    ("injection_on", {"pcm_pct": False}),
    ("volume_restore", {"volume_pct": False}),
    ("volume_restore", {"pcm_pct": False}),
])
def test_bool_is_not_accepted_as_zero_numeric_telemetry(stage, fields):
    f = Fake()
    f.changes[stage] = fields
    report = run(f)
    assert not report.all_pass
    index = {"silent_mute": 1, "injection_on": 2, "volume_restore": 10}[stage]
    assert report.stages[index].status == "failed"


def test_cleanup_fails_independently_without_masking_initial_error():
    f = Fake()
    f.changes["injection_on"] = {"guardian_restarted": False}
    f.errors["volume_restore"] = RuntimeError("restore error")
    f.errors["injection_off"] = RuntimeError("off error")
    report = run(f)
    assert report.abort_reason == h.STAGES[2] + ":invalid-evidence"
    assert report.cleanup_failures == ("volume_restore", "injection_off")
    assert report.cleanup_order == ("volume_restore", "injection_off")
    assert not report.all_pass


def test_cleanup_failed_after_successful_legacy_has_distinct_failure_record():
    f = Fake()
    f.changes["injection_off"] = {"injection_off": False}
    report = run(f)
    assert report.stages[8].status == "passed"
    assert report.cleanup_failures == ("injection_off",)
    assert report.stages[9].status == "failed"
    assert not report.all_pass


@pytest.mark.parametrize("step", [
    "quiet_preflight", "silent_mute", "injection_on",
    "post_close_and_sleep", "injection_off", "volume_restore",
])
def test_unexpected_private_fields_never_enter_report(step):
    f = Fake()
    f.changes[step] = {
        "private_transcript": "PRIVATE AUDIO TRANSCRIPT",
        "authorization": "Bearer MUST_NOT_LEAK",
        "debug_file": "/tmp/synthetic_fixture.png",
    }
    r = run(f)
    assert r.all_pass
    raw = str(r.as_json_data())
    assert "PRIVATE AUDIO TRANSCRIPT" not in raw
    assert "MUST_NOT_LEAK" not in raw
    assert "synthetic_fixture.png" not in raw


def test_e2e_harness_source_has_no_automatic_live_io_or_network_imports():
    import ast
    from pathlib import Path

    source = Path(h.__file__).read_text()
    tree = ast.parse(source)
    modules = set()
    for item in ast.walk(tree):
        if isinstance(item, ast.Import):
            modules.update(alias.name.split(".")[0] for alias in item.names)
        elif isinstance(item, ast.ImportFrom):
            modules.add((item.module or "").split(".")[0])
    assert not modules.intersection({
        "subprocess", "socket", "requests", "httpx", "urllib",
        "sounddevice", "pyaudio", "reachy_mini", "os", "threading",
    })
    assert "__main__" not in source
    assert "systemctl" not in source


@pytest.mark.parametrize("restored_pcm", [20, 37])
def test_synthetic_run_retains_recovery_when_pcm_differs_from_baseline(
    tmp_path, restored_pcm
):
    import hashlib
    import json

    from reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger import (
        RecoveryReceiptJournal,
    )
    from reachy_subconscious_expression_app.e2e_acceptance.safety_contracts import (
        RECOVERY_ACTIONS, RecoveryBaseline, WatchdogWitness,
    )
    from reachy_subconscious_expression_app.e2e_acceptance.source_recorder import (
        SourceOnlyEvidenceRecorder,
    )

    fake = Fake()
    fake.changes["volume_restore"] = {
        "target_pcm_pct": restored_pcm, "pcm_pct": restored_pcm,
    }
    private = tmp_path / "evidence"
    private.mkdir(mode=0o700)
    journal_path = private / "synthetic-receipt.jsonl"
    recorder = SourceOnlyEvidenceRecorder(RecoveryReceiptJournal(journal_path))
    prepared = recorder.prepare(
        run_id="synthetic-001", revision=SHA, baseline=RecoveryBaseline(60, 20, True),
        watchdog=WatchdogWitness(101, 102, 100.0, 99.0, 104.0, True, True, True),
        now_monotonic=100.0, now_wall=fake.now, operator_approved=True,
    )
    assert recorder.journal.audit(expected_anchor=prepared.durable_intent_tip).entries == 1

    report = run(fake)
    restored = restored_pcm == 20
    assert report.mode == "synthetic"
    assert report.all_pass is restored
    assert report.stages[10].status == ("passed" if restored else "failed")
    assert report.cleanup_order == ("volume_restore", "injection_off")
    assert report.cleanup_failures == (() if restored else ("volume_restore",))
    assert not h.check_three_consecutive([report] * 3)

    # Rehearse the hand-off with synthetic timings and digest-only observations.
    detached = report.as_json_data()["stages"]
    digests = {}
    anchor = prepared.durable_intent_tip
    for index in (*range(9), 10, 9):
        stage = detached[index]
        digest = hashlib.sha256(json.dumps(stage, sort_keys=True).encode()).hexdigest()
        digests[stage["name"]] = digest
        snapshot = recorder.record_stage(
            run_id=report.run_id, revision=report.head_sha, stage=stage["name"],
            started_monotonic=100.0, finished_monotonic=101.0,
            reported_pass=(stage["status"] == "passed"),
            observation_sha256=digest, at=fake.now, expected_prior_tip=anchor,
        )
        anchor = snapshot.tip_sha256
    if restored:
        for index, action in ((10, "volume_restore"), (9, "injection_off")):
            snapshot = recorder.report_cleanup(
                run_id=report.run_id, revision=report.head_sha, action=action,
                verified_observed=True, observation_sha256=digests[h.STAGES[index]],
                at=fake.now, expected_prior_tip=anchor,
            )
            anchor = snapshot.tip_sha256

    reopened = RecoveryReceiptJournal(journal_path).audit(expected_anchor=anchor)
    assert reopened.stage_results_by_run == ((report.run_id, h.STAGES),)
    assert reopened.pending(report.run_id) == (frozenset() if restored else RECOVERY_ACTIONS)


def test_run_exceeding_synthetic_time_budget_does_not_pass(monkeypatch):
    f = Fake()
    import itertools

    # Extra clock observations must remain deterministic, not raise
    # StopIteration during a future per-stage deadline refactor.
    ticks = itertools.chain((0.0,), itertools.repeat(h._MAX_RUN_S + 1.0))
    monkeypatch.setattr(h.time, "monotonic", lambda: next(ticks))
    result = run(f)
    assert not result.all_pass
    assert result.abort_reason == "missing-stage-or-exceeded-runtime"
    assert all(s.status == "passed" for s in result.stages)
    assert result.cleanup_order == ("volume_restore", "injection_off")


def test_preflight_probe_exception_does_not_mutate_or_clean_up():
    f = Fake()
    f.errors["quiet_preflight"] = RuntimeError("probe offline")
    result = run(f)
    assert not result.all_pass
    assert result.stages[0].status == "failed"
    assert f.events == ["quiet_preflight"]
    assert result.cleanup_order == ()


def test_six_stage_duration_over_limit_is_rejected():
    f = Fake()
    f.result["stages"]["6_close_clean"]["secs"] = 601
    result = run(f)
    assert not result.all_pass
    assert result.stages[3].status == "failed"
    assert f.events[-2:] == ["volume_restore", "injection_off"]


@pytest.mark.parametrize("field,value", [
    ("observed_head", "Bearer PRIVATE_SECRET_NOT_FOR_LOG"),
    ("observed_at", "PRIVATE_TOKEN_NON_TIMESTAMP"),
    ("guardian_state", "PRIVACY_SENSITIVE_TEXT"),
])
def test_invalid_allowed_field_value_does_not_leak_to_evidence(field, value):
    f = Fake()
    f.changes["quiet_preflight"] = {field: value}
    report = run(f)
    assert not report.all_pass
    assert report.stages[0].facts == {}
    assert value not in str(report.as_json_data())


def test_evidence_facts_cannot_be_modified_after_creation():
    original = {"observed_head": SHA, "motors_off": True}
    record = h.StageEvidence("test", "passed", original)
    original["observed_head"] = "0" * 40
    assert record.facts["observed_head"] == SHA
    with pytest.raises((AttributeError, TypeError)):
        record.facts["motors_off"] = False


def test_run_report_immutable_facts_and_json_copies():
    import json

    report = run(Fake())
    assert report.all_pass
    with pytest.raises((AttributeError, TypeError)):
        report.stages[0].facts["observed_head"] = "0" * 40
    exported = report.as_json_data()
    assert json.loads(json.dumps(exported)) == exported
    exported["stages"][0]["facts"]["motors_off"] = False
    assert report.stages[0].facts["motors_off"] is True
    assert report.all_pass


def test_stage_evidence_cannot_hold_nested_mutable_payload():
    with pytest.raises((ValueError, TypeError)):
        h.StageEvidence("test", "passed", {"nested": {"secret": "value"}})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf")])
def test_stage_record_rejects_nonfinite_direct_evidence(bad):
    with pytest.raises(ValueError):
        h.StageEvidence("test", "passed", {"quiet_seconds": bad})


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interrupt_during_restoration_still_attempts_injection_off(interruption):
    fake = Fake()
    fake.errors["volume_restore"] = interruption("synthetic interruption")
    result = run(fake)
    assert fake.events[-2:] == ["volume_restore", "injection_off"]
    assert result.cleanup_failures == ("volume_restore",)
    assert result.stages[10].status == "failed"
    assert result.stages[9].status == "passed"
    assert not result.all_pass


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, SystemExit])
def test_interrupt_during_injection_off_is_recorded_as_cleanup_failure(interruption):
    fake = Fake()
    fake.errors["injection_off"] = interruption("synthetic interruption")
    result = run(fake)
    assert fake.events[-2:] == ["volume_restore", "injection_off"]
    assert result.cleanup_failures == ("injection_off",)
    assert result.stages[9].status == "failed"
    assert result.stages[10].status == "passed"
    assert not result.all_pass
