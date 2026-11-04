"""Bounded, synthetic-only checks for proposed evidence-port contracts."""
from dataclasses import replace

import pytest

from reachy_subconscious_expression_app.e2e_acceptance.harness import STAGES
from reachy_subconscious_expression_app.e2e_acceptance import safety_contracts as c


SHA = "18ca2d9e5de98b6d0e172d882a8fe4d9c5bbb8f0"


def witness(**changes):
    values = dict(
        observed_by_pid=1234, acting_process_pid=5678,
        observed_monotonic=100.0, heartbeat_monotonic=99.0,
        expires_monotonic=104.0, independent_process=True,
        actively_monitoring=True, pcm_muted=True,
    )
    values.update(changes)
    return c.WatchdogWitness(**values)


def test_every_stage_has_a_positive_finite_provisional_deadline():
    assert len(STAGES) == len(c.STAGE_BUDGET_S) == 11
    for stage in STAGES:
        guard = c.stage_deadline(stage, 100.0)
        assert guard.passed(100.0)
        assert guard.passed(guard.expires_monotonic)
        assert not guard.passed(guard.expires_monotonic + 0.001)


@pytest.mark.parametrize("index", range(11))
def test_all_stages_timeout_fail_closed(index):
    stage = STAGES[index]
    limit = c.STAGE_BUDGET_S[index]
    assert not c.StageDeadline(stage, 0.0, limit).passed(limit + 1)
    with pytest.raises(ValueError):
        c.StageDeadline(stage, 0.0, limit + 0.1)


@pytest.mark.parametrize("clock", [
    -1, False, True, float("nan"), float("inf"), -float("inf"), "1",
])
def test_bad_monotonic_start_is_rejected(clock):
    with pytest.raises(ValueError):
        c.stage_deadline(STAGES[0], clock)


@pytest.mark.parametrize("clock", [
    -1, False, True, float("nan"), float("inf"), -float("inf"), "101",
])
def test_bad_finished_clock_cannot_pass(clock):
    assert not c.stage_deadline(STAGES[0], 100.0).passed(clock)


@pytest.mark.parametrize("limit", [
    0, -1, False, True, float("nan"), float("inf"), "2",
])
def test_bad_stage_limit_fails_closed(limit):
    with pytest.raises(ValueError):
        c.StageDeadline(STAGES[0], 100.0, limit)


def test_unknown_stage_denied():
    with pytest.raises(ValueError):
        c.stage_deadline("99_not_real", 10.0)


def test_valid_watchdog_witness_stays_valid_for_only_short_lease():
    proof = witness()
    assert proof.valid_at(100.0)
    assert not proof.valid_at(104.0)
    assert not proof.valid_at(100.0 - 2.0)


@pytest.mark.parametrize("field,value", [
    ("observed_by_pid", 5678),
    ("observed_by_pid", -1),
    ("observed_by_pid", False),
    ("acting_process_pid", 0),
    ("acting_process_pid", True),
    ("independent_process", False),
    ("actively_monitoring", False),
    ("pcm_muted", False),
    ("observed_monotonic", float("nan")),
    ("heartbeat_monotonic", float("inf")),
    ("expires_monotonic", float("inf")),
    ("heartbeat_monotonic", 102.0),
    ("heartbeat_monotonic", 96.0),
    ("observed_monotonic", 94.0),
    ("expires_monotonic", 106.0),
    ("expires_monotonic", 100.0),
])
def test_stale_collocated_or_invalid_witness_rejected(field, value):
    assert not witness(**{field: value}).valid_at(100.0)


def test_valid_mutation_gate_is_only_a_source_contract():
    proof = witness()
    assert c.mutation_gate(
        recovery_pending=frozenset(c.RECOVERY_ACTIONS),
        witness=proof, now_monotonic=100.0,
    )
    assert not c.mutation_gate(
        recovery_pending=frozenset({"volume_restore"}),
        witness=proof, now_monotonic=100.0,
    )
    assert not c.mutation_gate(
        recovery_pending=frozenset(c.RECOVERY_ACTIONS),
        witness=None, now_monotonic=100.0,
    )
    assert not c.mutation_gate(
        recovery_pending=frozenset(c.RECOVERY_ACTIONS),
        witness=proof, now_monotonic=104.0,
    )
    assert not c.mutation_gate(
        recovery_pending={"volume_restore", "injection_off"},
        witness=proof, now_monotonic=100.0,
    )


@pytest.mark.parametrize("vol,pcm,off", [
    (101, 0, True), (-1, 0, True), (0, float("nan"), True),
    (False, 0, True), (0, True, True),
    (0, 0, False), (0, 0, None),
])
def test_invalid_recovery_snapshot_fails(vol, pcm, off):
    with pytest.raises(ValueError):
        c.RecoveryBaseline(vol, pcm, off)


def test_valid_recovery_snapshot_and_run_id():
    c.RecoveryBaseline(60, 20, True)
    c.validate_identity("sample_0001", SHA)


@pytest.mark.parametrize("run_id,revision", [
    ("../bad", SHA), ("", SHA), ("a" * 65, SHA),
    ("good", "short"), ("good", "A" * 40), ("good", "0" * 41),
])
def test_invalid_run_revision_rejected(run_id, revision):
    with pytest.raises(ValueError):
        c.validate_identity(run_id, revision)


def test_live_ports_have_no_implementation():
    # Protocols are interface declarations only, not live implementations.
    for protocol in (
        c.ReadOnlyEvidencePort,
        c.AuthorizedMutatorPort,
        c.IndependentWatchdogPort,
        c.RecoveryPort,
    ):
        assert protocol.__dict__.get("_is_protocol") is True


def test_fake_watchdog_method_cannot_satisfy_source_gate():
    class UntrustedObject:
        def valid_at(self, now):
            return True

    assert not c.mutation_gate(
        recovery_pending=frozenset(c.RECOVERY_ACTIONS),
        witness=UntrustedObject(),
        now_monotonic=100.0,
    )


def test_invalid_watchdog_subclass_override_cannot_satisfy_gate():
    class UntrustedSubclass(c.WatchdogWitness):
        def valid_at(self, now):
            return True

    invalid = UntrustedSubclass(
        observed_by_pid=20, acting_process_pid=20,
        observed_monotonic=0.0, heartbeat_monotonic=0.0,
        expires_monotonic=0.0, independent_process=False,
        actively_monitoring=False, pcm_muted=False,
    )
    assert not c.mutation_gate(
        recovery_pending=frozenset(c.RECOVERY_ACTIONS),
        witness=invalid, now_monotonic=100.0,
    )
