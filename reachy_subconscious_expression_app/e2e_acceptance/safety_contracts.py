"""Source-only hardware-evidence port and watchdog/deadline contracts.

No implementation of a robot action, OS timer, subprocess, motor command,
microphone, network client or watchdog service is provided here. Verification
of a reported witness is NOT proof that an independent watchdog exists.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Mapping, Protocol

from .harness import STAGES

_RUN = re.compile(r"[A-Za-z0-9_-]{1,64}")
_SHA = re.compile(r"[0-9a-f]{40}")

# Provisional fail-closed limits for offline interface acceptance, in seconds.
# Do not claim these durations are validated against a real robot.
STAGE_BUDGET_S = (
    5.0, 10.0, 30.0, 60.0, 15.0, 120.0, 120.0, 180.0,
    30.0, 30.0, 30.0,
)
WATCHDOG_MAX_HEARTBEAT_AGE_S = 3.0
WATCHDOG_MAX_LEASE_S = 5.0
RECOVERY_ACTIONS = frozenset(("volume_restore", "injection_off"))


def _finite(value: object, *, min_value: float = 0.0) -> bool:
    return (type(value) in (float, int)
            and math.isfinite(value) and value >= min_value)


def validate_identity(run_id: str, git_sha: str) -> None:
    if not isinstance(run_id, str) or _RUN.fullmatch(run_id) is None:
        raise ValueError("invalid run identity")
    if not isinstance(git_sha, str) or _SHA.fullmatch(git_sha) is None:
        raise ValueError("invalid full source revision")


@dataclass(frozen=True)
class StageDeadline:
    """Read-only elapsed-time evaluation, NOT active cancellation."""

    stage: str
    started_monotonic: float
    timeout_s: float

    def __post_init__(self) -> None:
        if self.stage not in STAGES:
            raise ValueError("unknown stage")
        if not _finite(self.started_monotonic):
            raise ValueError("non-finite or negative clock")
        index = STAGES.index(self.stage)
        if not _finite(self.timeout_s, min_value=0.001):
            raise ValueError("invalid stage limit")
        if self.timeout_s > STAGE_BUDGET_S[index]:
            raise ValueError("deadline exceeds conservative stage budget")

    @property
    def expires_monotonic(self) -> float:
        return self.started_monotonic + self.timeout_s

    def passed(self, finished_monotonic: float) -> bool:
        # A callback that completed late NEVER receives a PASS, even if all
        # contents of its response would otherwise have passed validation.
        return (_finite(finished_monotonic) and
                finished_monotonic >= self.started_monotonic and
                finished_monotonic <= self.expires_monotonic)


def stage_deadline(stage: str, started: float) -> StageDeadline:
    if stage not in STAGES:
        raise ValueError("unknown stage")
    return StageDeadline(stage, started, STAGE_BUDGET_S[STAGES.index(stage)])


@dataclass(frozen=True)
class WatchdogWitness:
    """An *untrusted reported* witness, requiring independent observation.

    A real implementation must authenticate the watchdog and verify the
    witness source outside the Python process performing the action.
    """

    observed_by_pid: int
    acting_process_pid: int
    observed_monotonic: float
    heartbeat_monotonic: float
    expires_monotonic: float
    independent_process: bool
    actively_monitoring: bool
    pcm_muted: bool

    def valid_at(self, now_monotonic: float) -> bool:
        if (type(self.observed_by_pid) is not int
                or type(self.acting_process_pid) is not int
                or self.observed_by_pid <= 0 or self.acting_process_pid <= 0
                or self.observed_by_pid == self.acting_process_pid):
            return False
        if (self.independent_process is not True or
                self.actively_monitoring is not True or
                self.pcm_muted is not True):
            return False
        if any(not _finite(v) for v in (
            now_monotonic, self.observed_monotonic,
            self.heartbeat_monotonic, self.expires_monotonic
        )):
            return False
        age = now_monotonic - self.heartbeat_monotonic
        observation_age = now_monotonic - self.observed_monotonic
        lease = self.expires_monotonic - self.observed_monotonic
        return (0 <= age <= WATCHDOG_MAX_HEARTBEAT_AGE_S
                and 0 <= observation_age <= WATCHDOG_MAX_HEARTBEAT_AGE_S
                and 0 < lease <= WATCHDOG_MAX_LEASE_S
                and self.heartbeat_monotonic <= self.observed_monotonic
                and now_monotonic < self.expires_monotonic)


@dataclass(frozen=True)
class RecoveryBaseline:
    """Only safe scalar values required to plan restoring an old state."""

    volume_pct: float
    pcm_pct: float
    injection_previously_off: bool

    def __post_init__(self) -> None:
        if (not _finite(self.volume_pct) or self.volume_pct > 100
                or not _finite(self.pcm_pct) or self.pcm_pct > 100
                or self.injection_previously_off is not True):
            raise ValueError("unsafe or incomplete recovery baseline")


class ReadOnlyEvidencePort(Protocol):
    """Future independently reviewed robot-read-only probe (not implemented)."""

    def observe(self, stage: str) -> Mapping[str, Any]: ...


class AuthorizedMutatorPort(Protocol):
    """Future signed-approval-gated action port; intentionally unimplemented."""

    def request_guarded_action(self, action: str, nonce: str) -> None: ...


class IndependentWatchdogPort(Protocol):
    """Future out-of-process PCM/watchdog producer; intentionally unimplemented."""

    def observe_witness(self) -> WatchdogWitness: ...


class RecoveryPort(Protocol):
    """Future cleanup confirmation; never treat action request as completion."""

    def read_restoration_proof(self, action: str) -> Mapping[str, Any]: ...


def mutation_gate(*, recovery_pending: frozenset[str],
                  witness: WatchdogWitness | None, now_monotonic: float) -> bool:
    """Only validate a proposed source-only gate, NEVER authorize live action.

    This is not an authentication boundary. Real execution needs operator
    consent, independently verified receipts and a hardware safety latch.
    """
    # This is an offline source contract, not an authentication boundary.
    # Still reject arbitrary duck-typed objects and subclasses overriding
    # valid_at(): their reported PASS must not bypass the numeric invariants.
    return (type(recovery_pending) is frozenset and
            RECOVERY_ACTIONS.issubset(recovery_pending) and
            type(witness) is WatchdogWitness and
            WatchdogWitness.valid_at(witness, now_monotonic))
