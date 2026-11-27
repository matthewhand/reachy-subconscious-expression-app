"""Local-only tamper-*evident* offline safety-recovery receipt journal.

No robot control. Journal records are SHA256 hash chained, fsynced, and
permission restricted. Integrity is detectable against a separately retained
trusted head hash; an attacker who can rewrite the file can otherwise forge
a new chain. No private keys or external signatures are generated.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from .harness import STAGES
from .safety_contracts import (
    RECOVERY_ACTIONS, STAGE_BUDGET_S, RecoveryBaseline, validate_identity,
)

_HASH = re.compile(r"[0-9a-f]{64}")
_ZERO = "0" * 64
_LIMIT_BYTES = 1024 * 1024
_LIMIT_ENTRIES = 256
_LIMIT_LINE_BYTES = 4096
_SCHEMA = 1
_KIND = frozenset(("recovery_intent", "cleanup_proof", "stage_result"))
_ACTIONS = frozenset(("volume_restore", "injection_off"))


def _canonical(value: Mapping[str, Any]) -> bytes:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=True,
        allow_nan=False,
    ).encode("ascii")


def _time(value: datetime) -> str:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("journal time must have an explicit timezone")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _sha(value: object) -> bool:
    return isinstance(value, str) and _HASH.fullmatch(value) is not None


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for key, value in pairs:
        if key in data:
            raise ValueError("duplicated JSON receipt key")
        data[key] = value
    return data


@dataclass(frozen=True)
class LedgerSnapshot:
    tip_sha256: str
    entries: int
    pending_by_run: tuple[tuple[str, tuple[str, ...]], ...]
    revisions_by_run: tuple[tuple[str, str], ...]
    stage_results_by_run: tuple[tuple[str, tuple[str, ...]], ...]
    active_run: str | None = None
    last_at: str | None = None

    def revision(self, run_id: str) -> str:
        for known_run, revision in self.revisions_by_run:
            if known_run == run_id:
                return revision
        raise ValueError("no intent for run ID")

    def pending(self, run_id: str) -> frozenset[str]:
        matches = [frozenset(actions) for run, actions in self.pending_by_run
                   if run == run_id]
        if not matches:
            raise ValueError("no durable recovery intent for this run")
        return matches[0]


def _audit_bytes(raw: bytes, *, expected_anchor: str | None = None) -> LedgerSnapshot:
    """Verify full chain, strict schema, ordering, state and optional anchor."""
    if len(raw) > _LIMIT_BYTES:
        raise ValueError("receipt journal exceeds audit size limit")
    if expected_anchor is not None and not _sha(expected_anchor):
        raise ValueError("invalid trusted external journal anchor")
    tip = _ZERO
    intentions: dict[str, dict[str, Any]] = {}
    pending: dict[str, set[str]] = {}
    stage_results: dict[str, set[str]] = {}
    active_run: str | None = None
    last_time: datetime | None = None
    records = raw.splitlines(keepends=True)
    if len(records) > _LIMIT_ENTRIES:
        raise ValueError("receipt journal has too many entries")
    for number, line in enumerate(records, 1):
        if (not line.endswith(b"\n") or len(line) > _LIMIT_LINE_BYTES
                or line.count(b"\n") != 1):
            raise ValueError("torn, oversized or multiline journal receipt")
        try:
            record = json.loads(
                line, object_pairs_hook=_no_duplicate_keys,
                parse_constant=lambda value: (_ for _ in ()).throw(
                    ValueError("invalid nonfinite JSON constant")
                ),
            )
        except (ValueError, UnicodeError) as exc:
            raise ValueError("invalid receipt JSON") from exc
        if not isinstance(record, dict) or not _sha(record.get("hash")):
            raise ValueError("receipt hash missing")
        entry_hash = record.pop("hash")
        if set(record) != {
            "schema", "seq", "prev", "kind", "run", "revision",
            "at", "action", "proof", "baseline", "status", "elapsed_s",
        }:
            raise ValueError("receipt contains unknown or missing fields")
        if (type(record["schema"]) is not int or record["schema"] != _SCHEMA
                or type(record["seq"]) is not int or record["seq"] != number
                or record["prev"] != tip
                or not isinstance(record["kind"], str)
                or record["kind"] not in _KIND):
            raise ValueError("receipt chain, version or sequence differs")
        validate_identity(record["run"], record["revision"])
        try:
            parsed = datetime.fromisoformat(record["at"])
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid receipt timestamp") from exc
        if _time(parsed) != record["at"]:
            raise ValueError("receipt timestamp not canonical UTC")
        if last_time is not None and parsed < last_time:
            raise ValueError("receipt timestamps moved backwards")
        last_time = parsed
        if (hashlib.sha256(_canonical(record)).hexdigest() != entry_hash
                or _canonical({**record, "hash": entry_hash}) + b"\n" != line):
            raise ValueError("receipt hash or canonical encoding mismatch")
        tip = entry_hash
        run = record["run"]
        if record["kind"] == "recovery_intent":
            if any(pending.values()):
                raise ValueError("overlapping recovery intents")
            if (run in intentions or record["action"] is not None
                    or record["status"] != "pending"
                    or record["elapsed_s"] is not None
                    or record["proof"] is not None or
                    not isinstance(record["baseline"], dict) or
                    set(record["baseline"]) != {
                        "volume_pct", "pcm_pct", "injection_previously_off",
                    }):
                raise ValueError("invalid or repeated recovery intent")
            baseline = record["baseline"]
            # Reject JSON bools treated as numeric and NaN/Inf values.
            RecoveryBaseline(**baseline)
            intentions[run] = {"revision": record["revision"]}
            pending[run] = set(RECOVERY_ACTIONS)
            stage_results[run] = set()
            active_run = run
        elif record["kind"] == "cleanup_proof":
            if (run != active_run or run not in intentions
                    or intentions[run]["revision"] != record["revision"]
                    or record["baseline"] is not None
                    or record["status"] != "reported_verified"
                    or record["elapsed_s"] is not None
                    or not isinstance(record["action"], str)
                    or record["action"] not in _ACTIONS
                    or record["action"] not in pending[run]
                    or not _sha(record["proof"])
                    or (record["action"] == "injection_off"
                        and "volume_restore" in pending[run])):
                raise ValueError("unsupported, duplicate or unarmed cleanup proof")
            pending[run].remove(record["action"])
        else:
            if (run != active_run or run not in intentions
                    or not pending[run]
                    # Once any cleanup proof is recorded, the run is winding
                    # down. A later stage result would fabricate a restarted
                    # conversation after recovery already began.
                    or pending[run] != set(RECOVERY_ACTIONS)
                    or intentions[run]["revision"] != record["revision"]
                    or record["baseline"] is not None
                    or record["status"] not in ("reported_pass", "reported_fail")
                    or not isinstance(record["action"], str)
                    or record["action"] not in STAGES
                    or record["action"] in stage_results[run]
                    or not _sha(record["proof"])
                    or (record["elapsed_s"] is not None
                        and (type(record["elapsed_s"]) not in (int, float)
                             or not math.isfinite(record["elapsed_s"])
                             or record["elapsed_s"] < 0))
                    or (record["status"] == "reported_pass" and
                        (record["elapsed_s"] is None
                         or record["elapsed_s"] >
                         STAGE_BUDGET_S[STAGES.index(record["action"])]))):
                raise ValueError("invalid, duplicate or unauthorised stage receipt")
            stage_results[run].add(record["action"])
    if expected_anchor is not None and tip != expected_anchor:
        raise ValueError("journal differs from separately trusted anchor")
    return LedgerSnapshot(
        tip_sha256=tip, entries=len(records),
        pending_by_run=tuple(
            (run, tuple(sorted(actions))) for run, actions in sorted(pending.items())
        ),
        revisions_by_run=tuple(
            (run, item["revision"]) for run, item in sorted(intentions.items())
        ),
        stage_results_by_run=tuple(
            (run, tuple(sorted(actions))) for run, actions in sorted(stage_results.items())
        ),
        active_run=active_run,
        last_at=_time(last_time) if last_time is not None else None,
    )


class RecoveryReceiptJournal:
    """Explicit, durable local evidence store; never controls the robot.

    The caller must create a dedicated, owned 0700 directory first.
    All writes lock the file, verify the complete chain, append one record,
    flush and fsync. An invalid/torn ledger cannot be silently repaired.
    The returned tip hash must be anchored OUTSIDE this file for protection
    against a whole-file rewrite or truncation attack.
    """

    def __init__(self, path: Path):
        self.path = Path(path)
        if not self.path.is_absolute() or self.path.name in ("", ".", ".."):
            raise ValueError("journal must use an explicit absolute file path")

    def _open(self, *, create: bool) -> tuple[int, int]:
        parent = self.path.parent
        if parent.is_symlink():
            raise PermissionError("journal directory cannot be a symlink")
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        dir_fd = os.open(parent, dir_flags)
        try:
            ds = os.fstat(dir_fd)
            if (ds.st_uid != os.getuid() or stat.S_IMODE(ds.st_mode) != 0o700):
                raise PermissionError("journal directory must be owned mode 0700")
            file_flags = (os.O_RDWR | os.O_APPEND | os.O_CLOEXEC |
                          getattr(os, "O_NOFOLLOW", 0))
            if create:
                file_flags |= os.O_CREAT
            # Resolve the file through the exact directory descriptor
            # whose private ownership/mode were checked above. O_NOFOLLOW
            # on an absolute file path guards only its final component and
            # would follow a swapped *parent* directory symlink.
            file_fd = os.open(self.path.name, file_flags, 0o600, dir_fd=dir_fd)
            try:
                fstat = os.fstat(file_fd)
                pstat = os.stat(self.path.name, dir_fd=dir_fd,
                                follow_symlinks=False)
                # If the parent was renamed or swapped during validation,
                # fail closed rather than return a receipt at a stale path.
                current_dir = os.stat(parent, follow_symlinks=False)
                if (not stat.S_ISDIR(current_dir.st_mode) or
                        (current_dir.st_dev, current_dir.st_ino) !=
                        (ds.st_dev, ds.st_ino)):
                    raise PermissionError("journal directory identity changed")
                if (not stat.S_ISREG(fstat.st_mode) or
                        fstat.st_uid != os.getuid() or
                        stat.S_IMODE(fstat.st_mode) != 0o600 or
                        fstat.st_nlink != 1 or
                        (fstat.st_dev, fstat.st_ino) != (pstat.st_dev, pstat.st_ino)):
                    raise PermissionError("journal must be a private regular single-link file")
                # A stranded writer must never block a safety check forever.
                # Busy locks fail closed; the operator can inspect the ledger
                # later rather than quietly proceed without durable evidence.
                fcntl.flock(file_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                # Durable directory entry after a newly created file; this
                # is not a claim of safe filesystem-level crash recovery.
                if create:
                    os.fsync(dir_fd)
                return dir_fd, file_fd
            except BaseException:
                os.close(file_fd)
                raise
        except BaseException:
            os.close(dir_fd)
            raise

    @staticmethod
    def _close(dir_fd: int, file_fd: int) -> None:
        try:
            fcntl.flock(file_fd, fcntl.LOCK_UN)
        finally:
            os.close(file_fd)
            os.close(dir_fd)

    @staticmethod
    def _contents(fd: int) -> bytes:
        os.lseek(fd, 0, os.SEEK_SET)
        buffer = bytearray()
        while True:
            part = os.read(fd, min(65536, _LIMIT_BYTES + 1 - len(buffer)))
            if not part:
                break
            buffer.extend(part)
            if len(buffer) > _LIMIT_BYTES:
                raise ValueError("receipt file too large")
        return bytes(buffer)

    def audit(self, *, expected_anchor: str | None = None) -> LedgerSnapshot:
        """Read/verify only; never create or silently repair missing evidence."""
        dir_fd, fd = self._open(create=False)
        try:
            return _audit_bytes(self._contents(fd), expected_anchor=expected_anchor)
        finally:
            self._close(dir_fd, fd)

    def _append(self, *, kind: str, run: str, revision: str, at: datetime,
                action: str | None, proof: str | None,
                baseline: dict[str, Any] | None,
                status: str, elapsed_s: float | None,
                expected_prior_tip: str | None = None) -> LedgerSnapshot:
        validate_identity(run, revision)
        timestamp = _time(at)
        if kind not in _KIND:
            raise ValueError("unknown receipt kind")
        if expected_prior_tip is not None and not _sha(expected_prior_tip):
            raise ValueError("invalid expected prior receipt hash")
        dir_fd, fd = self._open(create=True)
        try:
            snapshot = _audit_bytes(self._contents(fd))
            if (expected_prior_tip is not None
                    and snapshot.tip_sha256 != expected_prior_tip):
                raise ValueError("journal changed since last trusted anchor")
            if snapshot.last_at is not None and timestamp < snapshot.last_at:
                raise ValueError("new receipt timestamp predates previous receipt")
            if snapshot.entries >= _LIMIT_ENTRIES:
                raise ValueError("receipt journal entry cap reached")
            known = {r: set(actions) for r, actions in snapshot.pending_by_run}
            if kind == "recovery_intent":
                if (run in known or action is not None or proof is not None or
                        status != "pending" or baseline is None
                        or any(known.values())):
                    raise ValueError("another recovery is pending or run already exists")
                RecoveryBaseline(**baseline)
            elif kind == "cleanup_proof":
                if (run not in known or snapshot.active_run != run or
                        snapshot.revision(run) != revision or
                        not isinstance(action, str) or
                        action not in _ACTIONS or action not in known[run] or
                        baseline is not None or status != "reported_verified" or
                        not _sha(proof) or
                        (action == "injection_off"
                         and "volume_restore" in known[run])):
                    raise ValueError("cleanup proof not armed or already recorded")
            else:
                existing = {r: set(v) for r, v in snapshot.stage_results_by_run}
                if (run not in known or snapshot.active_run != run or
                        not known[run] or
                        known[run] != set(RECOVERY_ACTIONS) or
                        snapshot.revision(run) != revision or
                        not isinstance(action, str) or action not in STAGES or
                        action in existing[run] or baseline is not None or
                        status not in ("reported_pass", "reported_fail") or
                        not _sha(proof) or
                        (elapsed_s is not None and
                         (type(elapsed_s) not in (int, float) or
                          not math.isfinite(elapsed_s) or elapsed_s < 0)) or
                        (status == "reported_pass" and
                         (elapsed_s is None or elapsed_s >
                          STAGE_BUDGET_S[STAGES.index(action)]))):
                    raise ValueError("invalid or duplicated stage receipt")
            record: dict[str, Any] = {
                "schema": _SCHEMA, "seq": snapshot.entries + 1,
                "prev": snapshot.tip_sha256, "kind": kind,
                "run": run, "revision": revision, "at": timestamp,
                "action": action, "proof": proof, "baseline": baseline,
                "status": status, "elapsed_s": elapsed_s,
            }
            entry_hash = hashlib.sha256(_canonical(record)).hexdigest()
            line = _canonical({**record, "hash": entry_hash}) + b"\n"
            if len(line) > _LIMIT_LINE_BYTES:
                raise ValueError("receipt record too large")
            os.lseek(fd, 0, os.SEEK_END)
            view = memoryview(line)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short journal write")
                view = view[written:]
            os.fsync(fd)
            result = _audit_bytes(self._contents(fd))
            if result.tip_sha256 != entry_hash:
                raise OSError("receipt verification changed after fsync")
            return result
        finally:
            self._close(dir_fd, fd)

    def arm_recovery(self, *, run_id: str, revision: str,
                     baseline: RecoveryBaseline, at: datetime,
                     expected_prior_tip: str | None = None) -> LedgerSnapshot:
        """Persist both cleanup obligations BEFORE any future side effect."""
        if not isinstance(baseline, RecoveryBaseline):
            raise ValueError("recovery baseline must be validated first")
        return self._append(
            kind="recovery_intent", run=run_id, revision=revision, at=at,
            action=None, proof=None, status="pending", elapsed_s=None,
            baseline={
                "volume_pct": baseline.volume_pct, "pcm_pct": baseline.pcm_pct,
                "injection_previously_off": baseline.injection_previously_off,
            },
            expected_prior_tip=expected_prior_tip,
        )

    def record_cleanup_proof(self, *, run_id: str, revision: str,
                             action: str, proof_sha256: str, at: datetime,
                             expected_prior_tip: str | None = None
                             ) -> LedgerSnapshot:
        """Record a *reported* independently verified cleanup obligation.

        Digest-only proof does not itself authenticate physical hardware.
        The live collector/attestor is intentionally not implemented.
        """
        return self._append(
            kind="cleanup_proof", run=run_id, revision=revision, at=at,
            action=action, proof=proof_sha256, baseline=None,
            status="reported_verified", elapsed_s=None,
            expected_prior_tip=expected_prior_tip,
        )

    def record_stage_result(self, *, run_id: str, revision: str,
                            stage: str, reported_pass: bool,
                            proof_sha256: str, at: datetime,
                            elapsed_s: float | None,
                            expected_prior_tip: str | None = None
                            ) -> LedgerSnapshot:
        """Hash-chain a *reported* observation, not a signed physical pass."""
        if type(reported_pass) is not bool:
            raise ValueError("stage status must be an explicit boolean")
        return self._append(
            kind="stage_result", run=run_id, revision=revision, at=at,
            action=stage, proof=proof_sha256, baseline=None,
            status="reported_pass" if reported_pass else "reported_fail",
            elapsed_s=elapsed_s, expected_prior_tip=expected_prior_tip,
        )
