# Reachy silent E2E — 11-stage source-only acceptance

**Issue #234. Status: offline harness + synthetic tests only. NOT a live
robot runner, hardware evidence, or approval for PR #225.**

The implementation is `reachy_subconscious_expression_app/e2e_acceptance/harness.py`.
It has no live backend, shell runner, robot SDK, HTTP client, audio or motor
access, installer, autorun service, or configuration writer. It takes
injected callbacks and refuses execution without `synthetic_evidence_only=True`.
This flag is not an OS security sandbox; it is an offline interface contract.
`check_three_consecutive()` intentionally refuses hardware certification.

## Actual legacy scripts and six-stage schema (read-only provenance)

- `~/reachy-e2e/e2e.py` reports six stages: `1_wake`, `2_connect`,
  `3_q1_paris`, `4_q2_blue_after_<N>s`, `5_hold_no_drop`, `6_close_clean`.
  Its old `all_pass` tests only those six, not physical teardown.
- `e2e200.sh` controls wake/greeting pacing and invokes the older tests.
- `silent215.sh` uses `silentlib.sh`: read-only quiet gate, mute plus PCM-0
  watchdog, inject_on, E2E. Its EXIT trap restores volume FIRST, then
  invokes inject_off.
- `inject_on.sh` / `inject_off.sh` **restart** guardian and WebUI, and are
  strictly outside this source-only task. None of these scripts was executed.

Script behavior is grounded in previous read-only source inspections, not a
claim about current hardware, live robot state or deployed revision.

## Exactly eleven separately recorded gates

| # | Mandatory acceptance evidence | Source |
|---|---|---|
| 01 | Approval + safe operating window; actual SLEEPING, motors & antenna torque off, wake armed, no speaking/aplay/chat, mic injection off, 120 seconds quiet, exact deployed SHA | Future guardian/daemon/process probes |
| 02 | Save actual pre-mute volume/PCM, then observe volume=0 and PCM=0 with watchdog running | Future `silentlib`-compatible probe |
| 03 | Observe injection enabled, authorized guardian/WebUI restart completion, PCM watchdog still running | Future authorized integration |
| 04 | Wake detector fired correctly | Legacy `1_wake` |
| 05 | Transport connected | Legacy `2_connect` |
| 06 | Synthetic question 1 passed | Legacy `3_q1_paris` |
| 07 | Pacing-dependent synthetic question 2 passed | Legacy `4_q2_blue_after_<N>s` |
| 08 | No unexpected drop or duplicate connection | Legacy `5_hold_no_drop` |
| 09 | Legacy clean close AND independently observed SLEEPING, motors & antennas off, wake armed, sender stopped, event-loop thread exited, transport closed, no speaking/chat/aplay | Legacy `6_close_clean` plus future probes |
| 10 | Injection flag and test-mic process absent, guardian/WebUI cleanly restarted, exact head | Future cleanup probe |
| 11 | Watchdog stopped, previous volume and the pre-mute PCM reading restored, no speaking/aplay | Future cleanup probe |

**Critical ordering:** The report displays stages 10 then 11, but the actual
cleanup sequence is **restore volume (11) first, then injection off (10)**,
matching the existing `silent215.sh` EXIT trap. Both cleanup callbacks are
attempted independently, including injection-off after restoration fails.
Partial mute attempts restoration; partial injection attempts both.
Preflight failure causes no mutation. Every not-run, skipped, stale,
malformed or failed proof prevents overall PASS.

The separate `SourceOnlyEvidenceRecorder` requires callers to record all
available stage receipts before the first cleanup proof. It is not
integrated into `run_synthetic()`. The complete positive recorded sequence
is **stage receipts 01–09,
11, 10; then `volume_restore` proof; then `injection_off` proof**. The
numbered report display remains 01–11. An interrupted, incomplete run may
still record cleanup proofs after its available stage receipts, but no
stage receipt may follow a cleanup proof.

Append and replay reject an injection-off proof before a volume-restoration
proof. Both proof obligations remain pending until an admissible
`volume_restore` proof is recorded; a completed injection-off callback
cannot bypass that gate. Proof admission checks the supplied evidence and its chronology. Physical
authenticity requires an independent attestor. Rejected proof must leave
the cleanup callbacks available. Stage 11 compares both the target and
observed PCM against the verified pre-mute reading. Matching a different
target leaves the stage failed.

A fixture-only integration test runs the harness, stores its stage digests
in the source recorder, then reopens the private receipt journal against its
tip hash. It covers matched and mismatched restoration and preserves both
pending cleanup receipts after a mismatched PCM result.

## Proof and privacy limitations

- Accept only explicit boolean results for the six named legacy stages,
  with bounded elapsed seconds. Reject unknown or missing names, conflicting
  legacy `all_pass`, malformed durations, and ambiguous question-2 stages.
- For local evidence, require timezone-aware `observed_at` within ten
  seconds. Require exact full Git SHA at preflight, post-close and injection
  removal. Boolean `False` is never accepted as numeric 0.
- Require observed *physical/daemon* safety facts, not merely a WebUI
  command accepted, a test script's exit code, or a string saying "closed".
- The synthetic runner stamps six-stage *fixture* results when read; it does
  not prove a physical audio/event timestamp. A future live adapter must
  collect stage-time proof independently.
- Extra probe payload fields are removed via allowlist. Exception text
  and raw legacy text/audio are never copied to the report; only a SHA-256
  digest of the old stage report is retained.
- In-memory per-stage evidence is defensively copied into immutable,
  scalar-only mappings. JSON exports are detached snapshots, not
  mutable references to the stored report. This is only in-process
  immutability, **not** cryptographic provenance, a signed receipt or a
  tamper-evident persisted hardware evidence chain.
- A test runner runtime bound is **not** a live timeout: hung callbacks,
  signals, power loss and partial OS restarts still need a separately
  reviewed watchdog, per-stage deadline and safe rollback. Synthetic
  KeyboardInterrupt/SystemExit during a cleanup callback is recorded as a
  failed probe so the second cleanup callback is still attempted; SIGKILL
  and genuine process death cannot be trapped inside this Python runner.
- A synthetic 11/11 result is marked `mode=synthetic`, is NEVER a hardware
  pass, and three such results cannot meet PR #225's acceptance requirement.
- There is no live backend, trusted attestor, persistent evidence chain or
  externally verified three-consecutive-runs algorithm yet. A downstream
  implementer must provide these, with explicit operator approval.

## Offline verification

    python3 -m pytest -q tests/unit/e2e_acceptance/test_harness.py
    python3 -m compileall -q reachy_subconscious_expression_app/e2e_acceptance
    git diff --check

All tests use in-process synthetic callbacks. No real robot, network,
inference, mic, sound hardware, motion, service restart or shell scripts.

## Required next live acceptance plan (NOT authorized here)

1. Recheck robot code revision, six-stage script copies, current guardian,
   safety locks, actual operating window and storage/rollback, read-only.
   Preserve every protected robot worktree, stash and backup.
2. Implement an independent, authorization-gated live probe adapter with
   tight deadlines, monitored mute and restart safety, append-only signed
   evidence, and fail-safe cleanup even after every injected fault.
3. With separate explicit owner approval, perform guarded synthetic-audio
   testing only outside household quiet hours (previously 20:00–09:00
   daily, historical until read-only reverified). Never run unauthorised
   injection or service restarts.
4. Verify stage 09 against actual motor torque-off, antenna-off, wake-armed,
   peer/sender closed and guardian SLEEPING; verify stage 10 and 11 restore
   paths on success and on each failure.
5. Collect THREE CONSECUTIVE **physical** 11/11 results at one verified
   exact deployed SHA, preserving every aborted/failed run. Require an
   independent reviewer and explicit separate merge/deployment approval.

Private issue #234 stays OPEN until this evidence exists; PR #225 remains
NO-GO for hardware deployment or merge.
