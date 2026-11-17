"""Source-only recorder tests run exclusively in private temp directories."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from reachy_subconscious_expression_app.e2e_acceptance.source_recorder import (
    SourceOnlyEvidenceRecorder,
)
from reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger import (
    RecoveryReceiptJournal,
)
from reachy_subconscious_expression_app.e2e_acceptance.safety_contracts import (
    RecoveryBaseline, WatchdogWitness, stage_deadline,
)
from reachy_subconscious_expression_app.e2e_acceptance.harness import STAGES


SHA = "18ca2d9e5de98b6d0e172d882a8fe4d9c5bbb8f0"
WHEN = datetime(2026, 11, 5, tzinfo=timezone.utc)


def witness(**kwargs):
    fields = dict(
        observed_by_pid=123, acting_process_pid=456,
        observed_monotonic=100.0, heartbeat_monotonic=99.0,
        expires_monotonic=104.0, independent_process=True,
        actively_monitoring=True, pcm_muted=True,
    )
    fields.update(kwargs)
    return WatchdogWitness(**fields)


@pytest.fixture
def recorder(tmp_path):
    d = tmp_path / "evidence"
    d.mkdir(mode=0o700)
    d.chmod(0o700)
    return SourceOnlyEvidenceRecorder(RecoveryReceiptJournal(d / "receipt.jsonl"))


def prepare(recorder, **kwargs):
    fields = dict(
        run_id="synthetic-01", revision=SHA,
        baseline=RecoveryBaseline(60, 20, True),
        watchdog=witness(), now_monotonic=100.0,
        now_wall=WHEN, operator_approved=True,
    )
    fields.update(kwargs)
    return recorder.prepare(**fields)


def stage(recorder, name=STAGES[0], started=100.0, finished=101.0,
          reported=True, sha="a" * 64):
    return recorder.record_stage(
        run_id="synthetic-01", revision=SHA,
        stage=name, started_monotonic=started,
        finished_monotonic=finished, reported_pass=reported,
        observation_sha256=sha, at=WHEN,
    )


def test_intent_is_durable_before_any_mock_action_or_stage_receipt(recorder):
    prepared = prepare(recorder)
    assert prepared.pending_cleanup == {
        "volume_restore", "injection_off",
    }
    assert recorder.journal.audit(
        expected_anchor=prepared.durable_intent_tip
    ).entries == 1
    assert recorder.pending_recovery(
        "synthetic-01", trusted_anchor=prepared.durable_intent_tip
    ) == prepared.pending_cleanup


@pytest.mark.parametrize("overrides", [
    {"operator_approved": False},
    {"operator_approved": None},
    {"watchdog": witness(independent_process=False)},
    {"watchdog": witness(observed_by_pid=456)},
    {"now_monotonic": 120.0},
    {"now_monotonic": float("nan")},
    {"revision": "bad"},
])
def test_preparation_denial_causes_no_journal_or_side_effects(recorder, overrides):
    with pytest.raises((ValueError, PermissionError)):
        prepare(recorder, **overrides)
    assert not recorder.journal.path.exists()


def test_offline_recorder_rejects_unvalidated_baseline(recorder):
    with pytest.raises(ValueError):
        prepare(recorder, baseline={"volume_pct": 60})


@pytest.mark.parametrize("index", range(11))
def test_all_stages_late_are_durable_reported_failures(recorder, index):
    prepare(recorder)
    name = STAGES[index]
    limit = stage_deadline(name, 100.0).timeout_s
    record = stage(recorder, name=name, finished=100 + limit + 0.001)
    last = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert last["kind"] == "stage_result"
    assert last["action"] == name
    assert last["status"] == "reported_fail"
    assert record.entries == 2
    assert recorder.pending_recovery("synthetic-01") == {
        "volume_restore", "injection_off",
    }


def test_bounded_stage_with_passed_observation_is_only_reported(recorder):
    prepare(recorder)
    stage(recorder, reported=True)
    last = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert last["status"] == "reported_pass"
    assert "report" not in last or last["status"] != "hardware_pass"


def test_explicit_failed_stage_remains_failed_even_within_budget(recorder):
    prepare(recorder)
    stage(recorder, reported=False)
    last = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert last["status"] == "reported_fail"


@pytest.mark.parametrize("invalid", [
    True, False, "150", float("nan"), float("inf"), -1,
])
def test_invalid_stage_clock_cannot_produce_pass(recorder, invalid):
    prepare(recorder)
    stage(recorder, finished=invalid)
    receipt = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    # A defective clock yields an explicit durable FAIL rather than a PASS.
    assert receipt["status"] == "reported_fail"
    assert recorder.pending_recovery("synthetic-01") == {
        "volume_restore", "injection_off",
    }


def test_invalid_stage_status_rejected_without_record(recorder):
    prepare(recorder)
    with pytest.raises(ValueError):
        stage(recorder, reported="yes")


@pytest.mark.parametrize("verified", [False, None, "true", 1])
def test_unverified_cleanup_never_clears_pending(recorder, verified):
    prepared = prepare(recorder)
    with pytest.raises(ValueError):
        recorder.report_cleanup(
            run_id="synthetic-01", revision=SHA, action="volume_restore",
            verified_observed=verified, observation_sha256="a" * 64,
            at=WHEN,
        )
    assert recorder.pending_recovery("synthetic-01") == prepared.pending_cleanup


def test_source_only_recovery_never_runs_an_action_on_reopen(recorder):
    prepare(recorder)
    ledger = recorder.journal
    reopened = SourceOnlyEvidenceRecorder(RecoveryReceiptJournal(ledger.path))
    assert reopened.pending_recovery("synthetic-01") == {
        "volume_restore", "injection_off",
    }
    result = reopened.report_cleanup(
        run_id="synthetic-01", revision=SHA, action="volume_restore",
        verified_observed=True, observation_sha256="b" * 64,
        at=WHEN,
    )
    assert result.pending("synthetic-01") == {"injection_off"}
    assert reopened.pending_recovery("synthetic-01") == {"injection_off"}


def test_verified_reported_cleanup_proofs_leave_no_recovery_obligations(recorder):
    prepare(recorder)
    for name in ("volume_restore", "injection_off"):
        recorder.report_cleanup(
            run_id="synthetic-01", revision=SHA, action=name,
            verified_observed=True, observation_sha256="a" * 64,
            at=WHEN,
        )
    assert recorder.pending_recovery("synthetic-01") == frozenset()


def test_stale_external_tip_detects_new_appended_events(recorder):
    first = prepare(recorder)
    stage(recorder)
    with pytest.raises(ValueError):
        recorder.pending_recovery(
            "synthetic-01", trusted_anchor=first.durable_intent_tip,
        )


def test_source_recorder_persists_true_elapsed_for_auditable_proof(recorder):
    prepare(recorder)
    stage(recorder, started=100.0, finished=102.25)
    entry = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert entry["elapsed_s"] == 2.25
    assert entry["status"] == "reported_pass"


def test_over_budget_elapsed_preserved_but_never_marked_pass(recorder):
    prepare(recorder)
    stage(recorder, started=100.0, finished=1000.0)
    entry = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert entry["elapsed_s"] == 900.0
    assert entry["status"] == "reported_fail"


def test_invalid_stage_clock_has_null_elapsed_and_failed_result(recorder):
    prepare(recorder)
    stage(recorder, started=100.0, finished=float("nan"))
    entry = json.loads(recorder.journal.path.read_text().splitlines()[-1])
    assert entry["elapsed_s"] is None
    assert entry["status"] == "reported_fail"


def test_preparation_rejects_overridden_untrusted_watchdog_class(recorder):
    class UntrustedSubclass(WatchdogWitness):
        def valid_at(self, now):
            return True

    reported = UntrustedSubclass(
        observed_by_pid=99, acting_process_pid=99,
        observed_monotonic=0, heartbeat_monotonic=0,
        expires_monotonic=0, independent_process=False,
        actively_monitoring=False, pcm_muted=False,
    )
    with pytest.raises(PermissionError):
        prepare(recorder, watchdog=reported)
    assert not recorder.journal.path.exists()


def test_complete_eleven_stage_recorder_flow_survives_reopen(recorder):
    prepared = prepare(recorder)
    prior_tip = prepared.durable_intent_tip
    execution_order = (*STAGES[:9], STAGES[10], STAGES[9])
    for number, name in enumerate(execution_order, 1):
        snapshot = recorder.record_stage(
            run_id="synthetic-01", revision=SHA, stage=name,
            started_monotonic=100.0 + number,
            finished_monotonic=101.0 + number, reported_pass=True,
            observation_sha256="a" * 64,
            at=WHEN + timedelta(seconds=number),
            expected_prior_tip=prior_tip,
        )
        prior_tip = snapshot.tip_sha256

    assert snapshot.entries == 12
    assert snapshot.pending("synthetic-01") == {
        "volume_restore", "injection_off",
    }
    volume = recorder.report_cleanup(
        run_id="synthetic-01", revision=SHA, action="volume_restore",
        verified_observed=True, observation_sha256="b" * 64,
        at=WHEN + timedelta(seconds=12), expected_prior_tip=prior_tip,
    )
    reopened = SourceOnlyEvidenceRecorder(
        RecoveryReceiptJournal(recorder.journal.path),
    )
    assert reopened.journal.audit(expected_anchor=volume.tip_sha256) == volume
    assert volume.entries == 13
    assert reopened.pending_recovery(
        "synthetic-01", trusted_anchor=volume.tip_sha256,
    ) == {"injection_off"}

    completed = reopened.report_cleanup(
        run_id="synthetic-01", revision=SHA, action="injection_off",
        verified_observed=True, observation_sha256="c" * 64,
        at=WHEN + timedelta(seconds=13),
        expected_prior_tip=volume.tip_sha256,
    )
    final_recorder = SourceOnlyEvidenceRecorder(
        RecoveryReceiptJournal(recorder.journal.path),
    )
    final = final_recorder.journal.audit(expected_anchor=completed.tip_sha256)
    assert final == completed
    assert final.entries == 14
    assert final.revision("synthetic-01") == SHA
    assert final.active_run == "synthetic-01"
    assert final_recorder.pending_recovery(
        "synthetic-01", trusted_anchor=completed.tip_sha256,
    ) == frozenset()
    assert final.stage_results_by_run == (
        ("synthetic-01", tuple(sorted(STAGES))),
    )

    records = [
        json.loads(line)
        for line in final_recorder.journal.path.read_text().splitlines()
    ]
    assert all(
        record["run"] == "synthetic-01" and record["revision"] == SHA
        for record in records
    )
    stages = [record["action"] for record in records if record["kind"] == "stage_result"]
    assert stages == list(execution_order)
    assert len(set(stages)) == 11
    assert [record["action"] for record in records[-2:]] == [
        "volume_restore", "injection_off",
    ]
