"""No-I/O robot-facing interface; local offline evidence journal orchestrator.

The recorder itself writes only to an explicitly provided local private
RecoveryReceiptJournal. It performs no hardware operations or probes.
Its recorded "passed" status is a *reported* synthetic/source-only verdict,
not physical hardware certification or a signed attestation.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
from datetime import datetime

from .harness import STAGES
from .receipt_ledger import LedgerSnapshot, RecoveryReceiptJournal
from .safety_contracts import (
    RECOVERY_ACTIONS, RecoveryBaseline, StageDeadline, WatchdogWitness,
    mutation_gate, stage_deadline, validate_identity,
)


@dataclass(frozen=True)
class PreparedRun:
    run_id: str
    revision: str
    durable_intent_tip: str
    pending_cleanup: frozenset[str]


class SourceOnlyEvidenceRecorder:
    """Combines independent-witness, timing and recovery-intent contracts.

    Nothing invokes a callback, network request, microphone or motor. The
    caller must provide all observations; the APIs never claim that such
    observations were authenticated or physically verified.
    """

    def __init__(self, journal: RecoveryReceiptJournal):
        if not isinstance(journal, RecoveryReceiptJournal):
            raise TypeError("a private explicit recovery journal is required")
        self.journal = journal

    def prepare(self, *, run_id: str, revision: str,
                baseline: RecoveryBaseline,
                watchdog: WatchdogWitness,
                now_monotonic: float, now_wall: datetime,
                operator_approved: bool) -> PreparedRun:
        validate_identity(run_id, revision)
        if operator_approved is not True:
            raise PermissionError("explicit operator acknowledgement is required")
        if (type(watchdog) is not WatchdogWitness or
                not WatchdogWitness.valid_at(watchdog, now_monotonic)):
            raise PermissionError("recent independent watchdog report required")
        # No mutation can be planned before a verified fsync'd cleanup-intent
        # record exists. A newly armed run holds both obligations, including
        # when a future action is interrupted after this return.
        snapshot = self.journal.arm_recovery(
            run_id=run_id, revision=revision,
            baseline=baseline, at=now_wall,
        )
        obligations = snapshot.pending(run_id)
        if not mutation_gate(
            recovery_pending=obligations,
            witness=watchdog, now_monotonic=now_monotonic,
        ):
            raise PermissionError("no verified recovery intent/watchdog gate")
        return PreparedRun(run_id, revision, snapshot.tip_sha256, obligations)

    def record_stage(self, *, run_id: str, revision: str,
                     stage: str, started_monotonic: float,
                     finished_monotonic: float, reported_pass: bool,
                     observation_sha256: str, at: datetime,
                     expected_prior_tip: str | None = None) -> LedgerSnapshot:
        if type(reported_pass) is not bool:
            raise ValueError("stage result needs explicit boolean")
        # StageDeadline validates finite clocks, known stage and proposed
        # conservative deadline. Late observations are always recorded as
        # failed, regardless of the reported content.
        deadline = stage_deadline(stage, started_monotonic)
        within_budget = deadline.passed(finished_monotonic)
        elapsed = (
            finished_monotonic - started_monotonic
            if (type(finished_monotonic) in (int, float)
                and math.isfinite(finished_monotonic)
                and finished_monotonic >= started_monotonic)
            else None
        )
        return self.journal.record_stage_result(
            run_id=run_id, revision=revision, stage=stage,
            reported_pass=reported_pass and within_budget,
            proof_sha256=observation_sha256, at=at,
            elapsed_s=elapsed, expected_prior_tip=expected_prior_tip,
        )

    def report_cleanup(self, *, run_id: str, revision: str,
                       action: str, verified_observed: bool,
                       observation_sha256: str, at: datetime,
                       expected_prior_tip: str | None = None
                       ) -> LedgerSnapshot:
        # Never clear a recovery obligation from an attempted request, a
        # timeout, missing evidence or a false/ambiguous result.
        if verified_observed is not True:
            raise ValueError("cleanup needs explicit observed restoration proof")
        return self.journal.record_cleanup_proof(
            run_id=run_id, revision=revision, action=action,
            proof_sha256=observation_sha256, at=at,
            expected_prior_tip=expected_prior_tip,
        )

    def pending_recovery(self, run_id: str, *,
                         trusted_anchor: str | None = None) -> frozenset[str]:
        """At startup, report pending obligations; do not auto-run cleanup."""
        snapshot = self.journal.audit(expected_anchor=trusted_anchor)
        return snapshot.pending(run_id)
