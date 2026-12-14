"""Private temp-only journal tests: no robot, network, audio or hardware."""
from __future__ import annotations

import hashlib
import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path

import pytest

from reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger import (
    RecoveryReceiptJournal,
)
from reachy_subconscious_expression_app.e2e_acceptance.safety_contracts import (
    RecoveryBaseline,
)

SHA = "18ca2d9e5de98b6d0e172d882a8fe4d9c5bbb8f0"
WRONG_SHA = "f" * 40
WHEN = datetime(2026, 11, 5, 0, 0, tzinfo=timezone.utc)
PROOF1 = hashlib.sha256(b"synthetic-observation-1").hexdigest()
PROOF2 = hashlib.sha256(b"synthetic-observation-2").hexdigest()


@pytest.fixture
def ledger(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    root.chmod(0o700)
    return RecoveryReceiptJournal(root / "receipt.jsonl")


def arm(ledger, run="synthetic-01", sha=SHA, anchor=None):
    return ledger.arm_recovery(
        run_id=run, revision=sha, baseline=RecoveryBaseline(60, 20, True),
        at=WHEN, expected_prior_tip=anchor,
    )


def stage(ledger, name="01_quiet_preflight", run="synthetic-01",
          sha=SHA, passed=True, proof=PROOF1, anchor=None, elapsed=1.0):
    return ledger.record_stage_result(
        run_id=run, revision=sha, stage=name, reported_pass=passed,
        proof_sha256=proof, at=WHEN, elapsed_s=elapsed,
        expected_prior_tip=anchor,
    )


def cleanup(ledger, action="volume_restore", run="synthetic-01",
            sha=SHA, proof=PROOF2, anchor=None):
    return ledger.record_cleanup_proof(
        run_id=run, revision=sha, action=action,
        proof_sha256=proof, at=WHEN, expected_prior_tip=anchor,
    )


def test_recovery_intent_is_fsynced_before_any_cleanup_or_stage_record(ledger):
    a = arm(ledger)
    assert a.entries == 1
    assert a.pending("synthetic-01") == {"volume_restore", "injection_off"}
    assert a.revision("synthetic-01") == SHA
    assert ledger.path.stat().st_mode & 0o777 == 0o600
    assert ledger.audit(expected_anchor=a.tip_sha256) == a
    assert ledger.path.read_bytes().endswith(b"\n")


def test_ledger_tracks_independent_cleanup_proofs_and_restart_recovery(ledger):
    a = arm(ledger)
    b = stage(ledger, anchor=a.tip_sha256)
    assert b.entries == 2
    assert b.stage_results_by_run == (
        ("synthetic-01", ("01_quiet_preflight",)),)
    c = cleanup(ledger, "volume_restore", anchor=b.tip_sha256)
    assert c.pending("synthetic-01") == {"injection_off"}
    # Reconstruct after a simulated process restart, with no actions run.
    reopened = RecoveryReceiptJournal(ledger.path)
    assert reopened.audit().pending("synthetic-01") == {"injection_off"}
    d = cleanup(reopened, "injection_off", anchor=c.tip_sha256)
    assert d.pending("synthetic-01") == frozenset()
    assert reopened.audit(expected_anchor=d.tip_sha256).entries == 4


def test_missing_log_is_not_silent_success(ledger):
    with pytest.raises(FileNotFoundError):
        ledger.audit()
    assert not ledger.path.exists()


def test_no_cleanup_proof_without_persisted_intent(ledger):
    with pytest.raises(ValueError):
        cleanup(ledger)
    # Failed proof may create an empty journal file, but no proof is appended.
    assert ledger.audit().entries == 0


def test_new_run_blocked_while_recovery_unfinished(ledger):
    arm(ledger)
    with pytest.raises(ValueError):
        arm(ledger, run="synthetic-02")
    assert ledger.audit().entries == 1
    cleanup(ledger, "volume_restore")
    with pytest.raises(ValueError):
        arm(ledger, run="synthetic-02")
    cleanup(ledger, "injection_off")
    assert arm(ledger, run="synthetic-02").entries == 4


@pytest.mark.parametrize("action", ["volume_restore", "injection_off"])
def test_duplicate_cleanup_never_appends(action, ledger):
    arm(ledger)
    if action == "injection_off":
        cleanup(ledger, "volume_restore")
    cleanup(ledger, action)
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        cleanup(ledger, action)
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize("kind", [
    "bad_stage", "99_unauthorised", "02_silent_injection_unknown",
])
def test_unknown_stage_denied(kind, ledger):
    arm(ledger)
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger, name=kind)
    assert ledger.path.read_bytes() == before


def test_duplicate_stage_not_appended(ledger):
    arm(ledger)
    stage(ledger)
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger, proof=PROOF2, passed=False)
    assert ledger.path.read_bytes() == before


@pytest.mark.parametrize("status", [1, 0, "true", None])
def test_stage_result_requires_explicit_bool(status, ledger):
    arm(ledger)
    with pytest.raises(ValueError):
        stage(ledger, passed=status)


@pytest.mark.parametrize("invalid_proof", [
    "", "ABC" * 21 + "F", "bad", "0" * 63, None, False,
])
def test_proof_digest_must_be_sha256(invalid_proof, ledger):
    arm(ledger)
    for fn in (lambda: cleanup(ledger, proof=invalid_proof),
               lambda: stage(ledger, proof=invalid_proof)):
        with pytest.raises(ValueError):
            fn()
    assert ledger.audit().entries == 1


@pytest.mark.parametrize("wrong_revision", [WRONG_SHA, "bad", "A" * 40])
def test_wrong_revision_never_corrupts_existing_log(wrong_revision, ledger):
    arm(ledger)
    before = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        cleanup(ledger, sha=wrong_revision)
    with pytest.raises(ValueError):
        stage(ledger, sha=wrong_revision)
    assert ledger.path.read_bytes() == before
    assert ledger.audit().entries == 1


def test_append_requires_previous_trusted_anchor_if_supplied(ledger):
    first = arm(ledger)
    with pytest.raises(ValueError):
        stage(ledger, anchor="0" * 64)
    with pytest.raises(ValueError):
        cleanup(ledger, anchor="X" * 64)
    assert ledger.audit(expected_anchor=first.tip_sha256) == first


def test_tamper_anchored_head_detects_truncated_valid_prefix(ledger):
    a = arm(ledger)
    b = stage(ledger)
    assert a.tip_sha256 != b.tip_sha256
    ledger.path.write_bytes(ledger.path.read_bytes().splitlines(keepends=True)[0])
    # The shortened chain is internally valid; the external trusted tip detects
    # the deletion. No signature or trusted external anchor is shipped here.
    assert ledger.audit().entries == 1
    with pytest.raises(ValueError):
        ledger.audit(expected_anchor=b.tip_sha256)


def test_plain_text_forgery_breaks_journal_hash(ledger):
    arm(ledger)
    data = ledger.path.read_bytes()
    assert b'"volume_pct":60' in data
    ledger.path.write_bytes(data.replace(b'"volume_pct":60', b'"volume_pct":61'))
    with pytest.raises(ValueError):
        ledger.audit()
    old = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger)
    assert ledger.path.read_bytes() == old


@pytest.mark.parametrize("damage", [
    lambda b: b[:-1],  # torn last line
    lambda b: b+b,  # repeated first seq and prev
    lambda b: b+b"{}",  # partial JSON record
    lambda b: b.replace(b'"schema":1', b'"schema":2'),
    lambda b: b.replace(b'"seq":1', b'"seq":0'),
])
def test_corrupt_torn_or_noncanonical_journal_fails_closed(damage, ledger):
    arm(ledger)
    ledger.path.write_bytes(damage(ledger.path.read_bytes()))
    with pytest.raises(ValueError):
        ledger.audit()
    old = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger)
    assert ledger.path.read_bytes() == old


def test_stage_receipt_is_explicitly_reported_not_certified(ledger):
    arm(ledger)
    result = stage(ledger, passed=False)
    data = json.loads(ledger.path.read_text().splitlines()[-1])
    assert data["status"] == "reported_fail"
    assert data["kind"] == "stage_result"
    assert data["proof"] == PROOF1
    assert result.entries == 2


def test_cleaned_run_can_start_new_run_without_deleting_old_history(ledger):
    arm(ledger)
    cleanup(ledger, "volume_restore")
    cleanup(ledger, "injection_off")
    arm(ledger, run="synthetic-02")
    snapshot = ledger.audit()
    assert snapshot.entries == 4
    assert snapshot.pending("synthetic-01") == frozenset()
    assert snapshot.pending("synthetic-02") == {
        "volume_restore", "injection_off",
    }


def test_file_ownership_permissions_are_enforced(ledger):
    arm(ledger)
    ledger.path.chmod(0o644)
    with pytest.raises(PermissionError):
        ledger.audit()


def test_directory_must_be_private_and_owned(ledger):
    arm(ledger)
    ledger.path.parent.chmod(0o755)
    with pytest.raises(PermissionError):
        ledger.audit()


def test_symlink_journal_file_is_rejected(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    dest = root / "target.txt"
    dest.write_text("do not touch")
    journal_path = root / "receipt.jsonl"
    journal_path.symlink_to(dest)
    journal = RecoveryReceiptJournal(journal_path)
    with pytest.raises(OSError):
        arm(journal)
    assert dest.read_text() == "do not touch"


def test_symlink_directory_is_rejected(tmp_path):
    root = tmp_path / "private"
    root.mkdir(mode=0o700)
    link = tmp_path / "alias"
    link.symlink_to(root, target_is_directory=True)
    with pytest.raises(PermissionError):
        arm(RecoveryReceiptJournal(link / "ledger.jsonl"))


def test_hardlink_file_is_rejected(ledger):
    arm(ledger)
    another = ledger.path.with_name("other.jsonl")
    os.link(ledger.path, another)
    with pytest.raises(PermissionError):
        ledger.audit()


def test_relative_path_is_refused():
    with pytest.raises(ValueError):
        RecoveryReceiptJournal(Path("relative/ledger.jsonl"))


def test_truncation_cannot_be_hidden_with_old_external_anchor(ledger):
    intent = arm(ledger)
    second = cleanup(ledger, "volume_restore")
    history = ledger.path.read_bytes()
    ledger.path.write_bytes(history.splitlines(keepends=True)[0])
    # A separately retained actual chain tip rejects the valid prefix.
    with pytest.raises(ValueError):
        ledger.audit(expected_anchor=second.tip_sha256)
    assert ledger.audit(expected_anchor=intent.tip_sha256).entries == 1


@pytest.mark.parametrize("bad_time", [
    datetime(2026, 11, 5), "2026-11-05", None,
])
def test_naive_or_invalid_time_refused(bad_time, ledger):
    with pytest.raises(ValueError):
        ledger.arm_recovery(
            run_id="test", revision=SHA, baseline=RecoveryBaseline(1, 2, True),
            at=bad_time,
        )


def test_invalid_encoded_receipt_key_duplicates_are_rejected(ledger):
    arm(ledger)
    original = ledger.path.read_bytes()
    altered = original.replace(b'"kind":"recovery_intent"',
                               b'"kind":"recovery_intent","kind":"recovery_intent"')
    assert altered != original
    ledger.path.write_bytes(altered)
    with pytest.raises(ValueError):
        ledger.audit()


def test_first_receipt_stays_durable_after_a_simulated_restart(ledger):
    first = arm(ledger)
    store = RecoveryReceiptJournal(ledger.path)
    state = store.audit(expected_anchor=first.tip_sha256)
    assert state.pending("synthetic-01") == frozenset({
        "volume_restore", "injection_off",
    })
    # A future recovery worker must explicitly restore both obligations;
    # simply re-opening the journal has no external side effects.
    assert store.audit().entries == 1


def test_externally_anchored_chain_rejects_whole_file_replacement(ledger):
    first = arm(ledger)
    ledger.path.write_bytes(b"")
    assert ledger.audit().entries == 0
    with pytest.raises(ValueError):
        ledger.audit(expected_anchor=first.tip_sha256)


def test_recovery_data_retains_only_bounded_scalar_values(ledger):
    arm(ledger)
    text = ledger.path.read_text()
    assert "60" in text and "20" in text
    assert "Authorization" not in text
    assert "transcript" not in text
    assert "private-path" not in text


def test_stage_receipt_may_not_reuse_different_revision(ledger):
    arm(ledger)
    state = ledger.audit()
    with pytest.raises(ValueError):
        stage(ledger, sha=WRONG_SHA)
    assert ledger.audit() == state


def test_oversized_receipt_file_denied_without_truncating(ledger):
    arm(ledger)
    ledger.path.write_bytes(b"x" * (1024 * 1024 + 1))
    oldsize = ledger.path.stat().st_size
    with pytest.raises(ValueError):
        ledger.audit()
    with pytest.raises(ValueError):
        cleanup(ledger)
    assert ledger.path.stat().st_size == oldsize


def _stage_worker(path: str, name: str, outcome_path: str):
    # Separate process, local synthetic ledger only. No real operations.
    j = RecoveryReceiptJournal(Path(path))
    try:
        j.record_stage_result(
            run_id="synthetic-01", revision=SHA, stage=name,
            reported_pass=True, proof_sha256=PROOF1, at=WHEN,
            elapsed_s=1.0,
        )
        Path(outcome_path).write_text("ok")
    except Exception as exc:
        Path(outcome_path).write_text(type(exc).__name__)


def test_bounded_parallel_local_writers_serialize_without_corrupting_chain(ledger, tmp_path):
    import multiprocessing

    arm(ledger)
    processes = []
    for i, name in enumerate(("01_quiet_preflight", "02_silent_mute")):
        result_file = tmp_path / f"result_{i}.txt"
        p = multiprocessing.Process(
            target=_stage_worker,
            args=(str(ledger.path), name, str(result_file)),
        )
        processes.append((p, result_file))
        p.start()
    for p, result_file in processes:
        p.join(timeout=5)
        if p.is_alive():
            p.terminate()
            p.join(timeout=2)
            pytest.fail("bounded synthetic writer blocked")
        assert p.exitcode == 0
        assert result_file.read_text() in ("ok", "BlockingIOError")
    # Nonblocking locking may reject one concurrent writer. That is correct
    # fail-closed behavior; only a deliberate subsequent retry may append it.
    existing = set(ledger.audit().stage_results_by_run[0][1])
    for name in ("01_quiet_preflight", "02_silent_mute"):
        if name not in existing:
            stage(ledger, name=name)
    snapshot = ledger.audit()
    assert snapshot.entries == 3
    assert snapshot.stage_results_by_run[0][1] == (
        "01_quiet_preflight", "02_silent_mute",
    )


def test_locked_ledger_fails_closed_without_waiting(ledger):
    import fcntl

    arm(ledger)
    fd = os.open(ledger.path, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            stage(ledger)
        with pytest.raises(BlockingIOError):
            ledger.audit()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    assert ledger.audit().entries == 1


def test_auditable_stage_receipt_includes_measured_elapsed(ledger):
    arm(ledger)
    stage(ledger, elapsed=2.5)
    record = json.loads(ledger.path.read_text().splitlines()[-1])
    assert record["elapsed_s"] == 2.5
    assert record["status"] == "reported_pass"


@pytest.mark.parametrize("elapsed", [
    None, -1, False, True, "1", float("nan"), float("inf"),
])
def test_stage_pass_requires_finite_nonnegative_elapsed(elapsed, ledger):
    arm(ledger)
    old = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger, elapsed=elapsed)
    assert ledger.path.read_bytes() == old


def test_stage_over_budget_cannot_be_reported_passed_directly(ledger):
    arm(ledger)
    with pytest.raises(ValueError):
        stage(ledger, elapsed=1000)
    assert ledger.audit().entries == 1
    stage(ledger, elapsed=1000, passed=False)
    last = json.loads(ledger.path.read_text().splitlines()[-1])
    assert last["status"] == "reported_fail"
    assert last["elapsed_s"] == 1000


def test_forged_over_budget_pass_rejected_even_with_recomputed_chain_hash(ledger):
    arm(ledger)
    stage(ledger, elapsed=1)
    entries = ledger.path.read_text().splitlines()
    record = json.loads(entries[-1])
    record["elapsed_s"] = 1000.0
    entry = {key: val for key, val in record.items() if key != "hash"}
    def canonical(obj):
        return json.dumps(
            obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
            allow_nan=False,
        )
    record["hash"] = hashlib.sha256(canonical(entry).encode()).hexdigest()
    entries[-1] = canonical(record)
    ledger.path.write_text("\n".join(entries) + "\n")
    with pytest.raises(ValueError):
        ledger.audit()


def test_valid_failed_stage_may_record_unavailable_clock_as_null(ledger):
    arm(ledger)
    stage(ledger, passed=False, elapsed=None)
    last = json.loads(ledger.path.read_text().splitlines()[-1])
    assert last["elapsed_s"] is None
    assert last["status"] == "reported_fail"


def test_stage_timestamp_cannot_precede_durable_intent(ledger):
    from datetime import timedelta

    arm(ledger)
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        ledger.record_stage_result(
            run_id="synthetic-01", revision=SHA,
            stage="01_quiet_preflight", reported_pass=True,
            proof_sha256=PROOF1, at=WHEN - timedelta(seconds=1),
            elapsed_s=1.0,
        )
    assert ledger.path.read_bytes() == original


def test_cleanup_timestamp_cannot_precede_durable_intent(ledger):
    from datetime import timedelta

    arm(ledger)
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        ledger.record_cleanup_proof(
            run_id="synthetic-01", revision=SHA,
            action="volume_restore", proof_sha256=PROOF1,
            at=WHEN - timedelta(seconds=1),
        )
    assert ledger.path.read_bytes() == original


def test_completed_old_run_cannot_accept_new_stage_after_next_intent(ledger):
    arm(ledger)
    cleanup(ledger, "volume_restore")
    cleanup(ledger, "injection_off")
    arm(ledger, run="synthetic-02")
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger, run="synthetic-01")
    assert ledger.path.read_bytes() == original


def test_completed_run_rejects_stage_after_both_cleanup_proofs(ledger):
    arm(ledger)
    cleanup(ledger, "volume_restore")
    cleanup(ledger, "injection_off")
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger)
    assert ledger.path.read_bytes() == original


def test_audit_rejects_overlapping_intents_with_correct_record_checksum(ledger):
    arm(ledger)
    first = json.loads(ledger.path.read_text().splitlines()[0])
    second = dict(first)
    second.update(seq=2, prev=first["hash"], run="synthetic-02")
    second.pop("hash")
    def canonical(data):
        return json.dumps(
            data, sort_keys=True, separators=(",", ":"),
            ensure_ascii=True, allow_nan=False,
        ).encode("ascii")
    second["hash"] = hashlib.sha256(canonical(second)).hexdigest()
    ledger.path.write_bytes(ledger.path.read_bytes() + canonical(second) + b"\n")
    with pytest.raises(ValueError):
        ledger.audit()
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        stage(ledger)
    assert ledger.path.read_bytes() == original


def test_backdated_receipt_fails_audit_with_consistent_checksum(ledger):
    from datetime import timedelta

    arm(ledger)
    stage(ledger)
    rows = ledger.path.read_text().splitlines()
    later = json.loads(rows[1])
    later["at"] = (WHEN - timedelta(seconds=1)).isoformat(timespec="microseconds")
    later.pop("hash")
    def canonical(v):
        return json.dumps(
            v, sort_keys=True, separators=(",", ":"),
            allow_nan=False, ensure_ascii=True,
        ).encode("ascii")
    later["hash"] = hashlib.sha256(canonical(later)).hexdigest()
    rows[1] = canonical(later).decode("ascii")
    ledger.path.write_text("\n".join(rows) + "\n")
    with pytest.raises(ValueError):
        ledger.audit()


def test_synthetic_partial_append_failure_leaves_no_usable_receipt(ledger, monkeypatch):
    import reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger as module

    original_write = module.os.write
    writes = [0]

    def partial_then_error(fd, buffer):
        writes[0] += 1
        if writes[0] == 1:
            return original_write(fd, bytes(buffer[:9]))
        raise OSError("synthetic interrupted append")

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "write", partial_then_error)
        with pytest.raises(OSError):
            arm(ledger)
    assert ledger.path.exists()
    assert len(ledger.path.read_bytes()) == 9
    with pytest.raises(ValueError):
        ledger.audit()
    with pytest.raises(ValueError):
        arm(ledger)


def test_synthetic_fsync_failure_never_returns_prepared_run(ledger, monkeypatch):
    import reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger as module

    original_fsync = module.os.fsync

    def fail_regular_file_fsync(fd):
        if stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("synthetic storage failure")
        return original_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "fsync", fail_regular_file_fsync)
        with pytest.raises(OSError):
            arm(ledger)

    # The append may remain visible in volatile cache after fsync failure,
    # but no caller received a successful confirmation or action permit.
    visible = ledger.audit()
    assert visible.entries == 1
    assert visible.pending("synthetic-01") == {
        "volume_restore", "injection_off",
    }
    with pytest.raises(ValueError):
        arm(ledger)


def test_eight_competing_synthetic_writers_have_no_damaged_chain(ledger, tmp_path):
    import multiprocessing
    from reachy_subconscious_expression_app.e2e_acceptance.harness import STAGES

    arm(ledger)
    contenders = []
    for index, name in enumerate(STAGES[:8]):
        result = tmp_path / f"writer-{index}.txt"
        process = multiprocessing.Process(
            target=_stage_worker, args=(str(ledger.path), name, str(result)),
        )
        process.start()
        contenders.append((name, process, result))
    for name, process, result in contenders:
        process.join(timeout=5)
        if process.is_alive():
            process.terminate()
            process.join(timeout=2)
            pytest.fail("synthetic concurrent writer exceeded bounded wait")
        assert process.exitcode == 0
        assert result.read_text() in ("ok", "BlockingIOError")
    existing = set(ledger.audit().stage_results_by_run[0][1])
    for name, _, _ in contenders:
        if name not in existing:
            stage(ledger, name=name)
    snapshot = ledger.audit()
    assert snapshot.entries == 9
    assert snapshot.stage_results_by_run[0][1] == tuple(sorted(STAGES[:8]))


def test_stage_cannot_follow_first_cleanup_proof_even_with_second_pending(ledger):
    """No conversation/stage work can resume after teardown begins."""
    arm(ledger)
    cleanup(ledger, "volume_restore")
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError, match="stage|cleanup|recovery"):
        stage(ledger, name="02_silent_mute")
    assert ledger.path.read_bytes() == original


def test_audit_rejects_rehashed_stage_resumption_after_cleanup(ledger):
    """Full-chain audit must reject plausible but impossible stage chronology."""
    arm(ledger)
    last = cleanup(ledger, "volume_restore")
    forged = {
        "schema": 1, "seq": 3, "prev": last.tip_sha256,
        "kind": "stage_result", "run": "synthetic-01", "revision": SHA,
        "at": WHEN.isoformat(timespec="microseconds"),
        "action": "02_silent_mute", "proof": PROOF1,
        "baseline": None, "status": "reported_pass", "elapsed_s": 1.0,
    }
    def encode(value):
        return json.dumps(
            value, sort_keys=True, separators=(",", ":"),
            ensure_ascii=True, allow_nan=False,
        ).encode("ascii")
    forged["hash"] = hashlib.sha256(encode(forged)).hexdigest()
    with ledger.path.open("ab") as handle:
        handle.write(encode(forged) + b"\n")
    with pytest.raises(ValueError, match="stage|cleanup|recovery"):
        ledger.audit()


def test_parent_directory_swap_cannot_redirect_journal_writes(
    tmp_path, monkeypatch,
):
    """Race the validated parent dir against a symlink to a second folder."""
    import reachy_subconscious_expression_app.e2e_acceptance.receipt_ledger as module

    original = tmp_path / "private"
    relocated = tmp_path / "previous-private"
    outside = tmp_path / "outside"
    original.mkdir(mode=0o700)
    outside.mkdir(mode=0o700)
    original.chmod(0o700)
    outside.chmod(0o700)
    ledger = RecoveryReceiptJournal(original / "receipt.jsonl")
    os_open = module.os.open
    swapped = False

    def swap_after_verified_dir_open(path, flags, mode=0o777, **kwargs):
        nonlocal swapped
        descriptor = os_open(path, flags, mode, **kwargs)
        if (not swapped and os.fspath(path) == str(original)
                and flags & os.O_DIRECTORY):
            swapped = True
            original.rename(relocated)
            original.symlink_to(outside, target_is_directory=True)
        return descriptor

    with monkeypatch.context() as patch:
        patch.setattr(module.os, "open", swap_after_verified_dir_open)
        with pytest.raises((PermissionError, ValueError), match="directory|path|identity"):
            arm(ledger)

    assert swapped
    assert not (outside / "receipt.jsonl").exists()
    assert not (relocated / "receipt.jsonl").exists() or (
        (relocated / "receipt.jsonl").stat().st_size == 0
    )


def test_injection_off_cleanup_rejected_before_volume_without_mutation(ledger):
    before = arm(ledger)
    original = ledger.path.read_bytes()
    with pytest.raises(ValueError):
        cleanup(ledger, "injection_off", anchor=before.tip_sha256)
    assert ledger.path.read_bytes() == original
    after = ledger.audit(expected_anchor=before.tip_sha256)
    assert after == before
    assert after.entries == 1
    assert after.pending("synthetic-01") == {"volume_restore", "injection_off"}


@pytest.mark.parametrize("complete", [False, True])
def test_reversed_cleanup_history_rejected_with_recomputed_hashes(ledger, complete):
    arm(ledger)
    cleanup(ledger, "volume_restore")
    cleanup(ledger, "injection_off")
    records = [json.loads(line) for line in ledger.path.read_text().splitlines()]
    records[1]["action"], records[2]["action"] = (
        records[2]["action"], records[1]["action"],
    )
    if not complete:
        records = records[:2]

    def canonical(record):
        return json.dumps(
            record, sort_keys=True, separators=(",", ":"),
            ensure_ascii=True, allow_nan=False,
        ).encode("ascii")

    # A fully rehashed schema-1 chain isolates semantic order from integrity.
    previous = "0" * 64
    lines = []
    for number, record in enumerate(records, 1):
        record.pop("hash")
        record.update(seq=number, prev=previous)
        previous = hashlib.sha256(canonical(record)).hexdigest()
        record["hash"] = previous
        lines.append(canonical(record) + b"\n")
    forged = b"".join(lines)
    ledger.path.write_bytes(forged)

    reopened = RecoveryReceiptJournal(ledger.path)
    error = "unsupported, duplicate or unarmed cleanup proof"
    with pytest.raises(ValueError, match=error):
        reopened.audit()  # No external anchor: replay must reject the order.
    with pytest.raises(ValueError, match=error):
        if complete:
            arm(reopened, run="synthetic-02")
        else:
            cleanup(reopened, "volume_restore")
    assert ledger.path.read_bytes() == forged
