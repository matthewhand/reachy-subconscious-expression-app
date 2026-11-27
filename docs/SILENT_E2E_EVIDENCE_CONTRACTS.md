# Reachy issue #234 — source-only evidence interface milestone

**Status: offline interfaces and synthetic/local-only verification. This
is NOT a robot runner, signed hardware attestation or merge permission.**

Modules in this milestone:

- `e2e_acceptance/safety_contracts.py` defines proposed read-only evidence,
  authorized-mutation, independent-watchdog and restoration-proof interfaces.
  It provides provisional per-stage elapsed-time checks, bounded recovery
  snapshots and untrusted watchdog witness validation; no live ports exist.
- `e2e_acceptance/receipt_ledger.py` provides private-local fsynced,
  SHA-256-chained JSONL recovery intents, reported stage outcomes and
  independently reported cleanup receipts.
- `e2e_acceptance/source_recorder.py` joins the interfaces: no mutation may
  be planned before both cleanup obligations have been fsynced to a
  journal; late observations become reported failures, and unverified
  cleanup requests cannot clear obligations.
- `tests/unit/e2e_acceptance/test_*.py` uses in-process fake witnesses and
  private pytest temp directories. No robot or audio is contacted.

`run_synthetic()` catches simulated callback interruptions and attempts
cleanup in volume-then-injection order. It has no recorder parameter and
does not call `SourceOnlyEvidenceRecorder`. The recorder protocol below
applies to independent callers and future integrations; the harness and
recorder are not wired together. The numbered report display is unchanged.
No auto-start, command-line entrypoint, real robot client, ROS 2 node,
microphone, PCM driver, motor operation, service restart or paid inference
is added.

## Intended future integration sequence (not executed)

1. A separately approved observer independently verifies SLEEPING, motor
   and antenna torque OFF, wake armed, absent active audio/chat, exact
   deployed SHA and an allowed window. UI strings alone are insufficient.
2. A real out-of-process watchdog (NOT implemented) monitors mute and
   silence. A `WatchdogWitness` currently rejects collocated PIDs, stale
   heartbeat, expired/overlong leases and false PCM checks. Caller-supplied
   PIDs/booleans are NOT authenticated evidence of actual independence.
   The proposed gate checks the exact witness type and its original
   numeric validator: an arbitrary object or subclass overriding
   `valid_at()` cannot provide a fictitious pass. This remains an
   in-process data check, not hardware watchdog authentication.
3. A future approved broker collects **pre-mutation** volume/PCM values
   with injection OFF, and commits a durable `recovery_intent` record for
   both `volume_restore` and `injection_off` BEFORE making any change.
   The source-only `prepare()` method never invokes an actual mutator.
4. All eleven named stages receive a conservative proposed elapsed-time
   budget. `record_stage()` stores `reported_fail` for late observations
   even when their other facts say pass. It does NOT interrupt hung calls,
   kill a process or implement an independent live timeout.
5. A future approved executor restores original volume **first**, then
   disables test-mic injection and independently verifies both. Both
   cleanup callbacks must be attempted independently, including injection
   removal after restoration fails. This milestone only records supplied
   observations: proof admission is not physical authentication. An
   attempted, failed or missing cleanup cannot clear its proof obligation.
6. Any claimed observation is represented by a SHA-256 digest only.
   `reported_pass`, `reported_fail` and `reported_verified` are NOT real
   physical safety certification; genuine signed source attestation
   remains unimplemented.

## Auditable elapsed-time receipts

- Every reported stage receipt records its `elapsed_s` as a finite,
  nonnegative measured number. A `reported_pass` requires a non-null
  elapsed value at or below that stage's provisional limit.
- Expired stages are persisted as `reported_fail` with the actual
  elapsed value. Bad/unknown clocks may use null elapsed **only** for
  `reported_fail`. An independent journal audit re-checks timing.
- Even a deliberately recomputed SHA-256 record hash cannot turn an
  over-budget duration into a valid reported pass. The ledger still
  cannot authenticate a caller's clock or force-cancel blocked work.

## Restart, journal and tamper limitations

- `recovery_intent` arms both cleanup obligations. A second run cannot
  start while either obligation is outstanding. `audit()` and
  `pending_recovery()` report pending actions on reopen after a simulated
  restart. **Nothing automatically performs recovery**. Replay audit
  and append validation reject overlapping unfinished intents. Inactive
  or completed runs cannot receive later stage receipts.
- Only an exact run and revision can report cleanup. Missing, duplicate,
  wrong-revision or malformed proof is rejected. Record all available
  stage receipts before the first cleanup proof. A complete positive run
  records stages **01–09, 11, 10**, then `volume_restore` proof, then
  `injection_off` proof; the numbered report display remains 01–11.
  Interrupted, incomplete runs may still record cleanup after the stage
  receipts actually available. Once the first cleanup proof is recorded,
  no further stage receipts are allowed, even while the second recovery
  obligation remains pending.
- Append validation and full-chain replay both require `volume_restore`
  proof before `injection_off` proof. Both obligations remain pending
  until an admissible volume-restoration proof is recorded; successful
  execution of the injection-off callback cannot bypass this rule. After
  volume proof is accepted, injection-off proof is still required. Proof
  rejection must not prevent either cleanup callback from being attempted.
  Recomputed receipt hashes do not bypass these chronology checks.
- The journal stores bounded scalar baseline settings, stage identity
  and hashes, never transcripts, audio, personal images, raw robot logs
  or credentials.
- Entries have a strict canonical JSON schema, sequence numbers and
  SHA-256 previous-record hashes. Each append is fsynced under an
  exclusive **nonblocking** lock. The file must be owned/private mode
  0600 inside an owner-only 0700 directory. File access is resolved
  relative to the already-validated directory file descriptor, and a
  detected parent rename/symlink swap fails closed rather than redirecting
  a receipt to another directory. This is not protection against arbitrary
  malicious same-UID filesystem access or later path replacement.
  Busy writers fail closed; torn/invalid histories cannot be silently
  repaired or appended to.
  Journal timestamps must be canonical UTC and nondecreasing across the
  full chain. An observed backwards clock blocks new records until
  independently investigated. A trusted external clock is not included.
- The schema version remains **1**, but the stricter chronology checks
  reject legacy journals with injection-off proof before volume proof,
  including reversed proofs in an earlier completed run. Such a journal
  fails the full-chain audit even if it passed an older implementation.
  Preserve its raw evidence: do not automatically reorder, rehash,
  truncate or migrate rejected records. An audit error never establishes
  recovery success or permission to clear cleanup obligations.
- A separately retained trusted journal `tip_sha256` is required to detect
  deletion of an otherwise valid history suffix. SHA-256 chains are
  NOT digital signatures. Someone who can rewrite the entire journal
  and compute new hashes can forge a valid chain unless an external
  trustworthy anchor is kept. No TPM, signed receipt, write-once media
  or trusted hardware observer is part of this milestone.
- `fsync` durability is tested against ordinary local reopen/replay only.
  Sudden power loss, compromised same-UID filesystem access, failed storage,
  SIGKILL before the intent is durable, and reboot-time control of actual
  injection/torque all require independent hardware acceptance. Offline
  injected partial writes, fsync faults and concurrent writers establish
  only fail-closed software behavior, not real power-loss recovery.
- This is Linux/Ubuntu source code using local `fcntl` locking, not a
  cross-host durable execution engine. The future real cleanup agent must
  run independently and respond to unresolved obligations after restart.

## Local offline acceptance

    python3 -m pytest -q tests/unit/e2e_acceptance
    python3 -m compileall -q reachy_subconscious_expression_app/e2e_acceptance
    git diff --check

The next authorized hardware milestone needs a trustworthy operator permit,
authenticated observer and watchdog, bounded live stage cancellation,
observed physical motor/antenna torque and safe cleanup even across
power/service failure, signed or anchored receipts, and three complete
consecutive physical 11/11 runs. Issue #234 remains OPEN.

**GO only for source-only peer review. NO-GO for live operation,
deployment or safety-critical merge without separate authorization.**
