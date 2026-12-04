"""Fail-closed 11-stage synthetic acceptance harness for Reachy (issue #234).

No live robot, subprocess, network, audio or motor backend is provided.
Real-robot E2E needs a separate authorized adapter and independent review.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any, Callable, Mapping, Protocol

STAGES = (
    "01_quiet_preflight", "02_silent_mute", "03_injection_on",
    "04_wake", "05_connect", "06_synthetic_q1", "07_synthetic_q2",
    "08_hold_no_drop", "09_clean_close_and_sleep",
    "10_injection_off", "11_volume_restore",
)
_SHA = re.compile(r"[0-9a-f]{40}")
_Q2 = re.compile(r"4_q2_blue_after_[0-9]{1,3}s")
_RUN_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TRUE = {
    0: ("operator_approved", "approved_operating_window", "motors_off",
        "antennas_off", "wake_armed", "injection_off"),
    1: ("watchdog_alive",),
    2: ("injection_enabled", "guardian_restarted", "webui_restarted",
        "watchdog_alive"),
    8: ("motors_off", "antennas_off", "wake_armed", "transport_closed",
        "mic_sender_stopped", "conv_thread_stopped"),
    9: ("injection_off", "guardian_restarted", "webui_restarted",
        "test_mic_env_removed"),
    10: ("watchdog_stopped", "volume_restore_verified"),
}
_FALSE = {
    0: ("speaking", "chat_active", "audio_player_active"),
    8: ("speaking", "chat_active", "audio_player_active"),
    9: ("test_mic_process_active",),
    10: ("speaking", "audio_player_active"),
}
_MAX_AGE = 10.0  # Evidence must be newly read, not old state.
_MAX_RUN_S = 1800.0

# Only retain scalar, non-sensitive evidence keys. A faulty or compromised
# future probe must not write transcripts, tokens, file paths or audio bytes
# into the acceptance report simply by adding extra JSON fields.
_SAFE_FIELDS = {
    0: ("operator_approved", "approved_operating_window", "motors_off",
        "antennas_off", "wake_armed", "injection_off", "speaking",
        "chat_active", "audio_player_active", "guardian_state",
        "observed_head", "quiet_seconds", "aplay_count"),
    1: ("watchdog_alive", "volume_pct", "pcm_pct",
        "previous_volume_pct", "previous_pcm_pct"),
    2: ("injection_enabled", "guardian_restarted", "webui_restarted",
        "watchdog_alive", "pcm_pct"),
    8: ("legacy_ok", "legacy_secs", "legacy_key", "motors_off",
        "antennas_off", "wake_armed", "transport_closed", "mic_sender_stopped",
        "conv_thread_stopped", "guardian_state", "observed_head",
        "injection_enabled", "speaking", "chat_active", "audio_player_active"),
    9: ("injection_off", "guardian_restarted", "webui_restarted",
        "test_mic_env_removed", "test_mic_process_active", "observed_head"),
    10: ("watchdog_stopped", "volume_restore_verified", "volume_pct",
         "target_pcm_pct", "pcm_pct", "speaking", "audio_player_active"),
}


@dataclass(frozen=True)
class StageEvidence:
    name: str
    status: str  # passed / failed / not_run; skipped never means PASS
    facts: Mapping[str, Any] = field(default_factory=dict)
    reason: str = ""

    def __post_init__(self) -> None:
        # Frozen dataclasses do not freeze dictionaries. Copy first to avoid
        # external mutation, then forbid all in-place changes to the facts.
        # Evidence values are deliberately scalar; mutable nested values
        # cannot be retained in a supposedly immutable acceptance record.
        if not isinstance(self.facts, Mapping):
            raise TypeError("stage facts must be a mapping")
        if any(not isinstance(k, str) or type(v) not in
               (str, bool, int, float, type(None))
               or (type(v) is float and not math.isfinite(v))
               for k, v in self.facts.items()):
            raise ValueError("stage facts must have string keys and finite scalar values")
        object.__setattr__(self, "facts", MappingProxyType(dict(self.facts)))


@dataclass(frozen=True)
class RunReport:
    mode: str
    run_id: str
    head_sha: str
    stages: tuple[StageEvidence, ...]
    all_pass: bool
    cleanup_order: tuple[str, ...]
    cleanup_failures: tuple[str, ...] = ()
    legacy_sha256: str | None = None
    abort_reason: str | None = None

    def as_json_data(self) -> dict[str, Any]:
        # dataclasses.asdict() deepcopies MappingProxyType and fails. Build a
        # detached JSON-compatible snapshot without modifying stored evidence.
        return {
            "mode": self.mode,
            "run_id": self.run_id,
            "head_sha": self.head_sha,
            "stages": [
                {"name": stage.name, "status": stage.status,
                 "facts": dict(stage.facts), "reason": stage.reason}
                for stage in self.stages
            ],
            "all_pass": self.all_pass,
            "cleanup_order": list(self.cleanup_order),
            "cleanup_failures": list(self.cleanup_failures),
            "legacy_sha256": self.legacy_sha256,
            "abort_reason": self.abort_reason,
        }


def _recent(value: object, now: datetime) -> bool:
    if not isinstance(value, str):
        return False
    try:
        timestamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    if timestamp.tzinfo is None or now.tzinfo is None:
        return False
    seconds = (now.astimezone(timezone.utc) -
               timestamp.astimezone(timezone.utc)).total_seconds()
    return -2.0 <= seconds <= _MAX_AGE


def _bounded(value: object, low: float, high: float) -> bool:
    return type(value) in (float, int) and math.isfinite(value) and low <= value <= high


def _valid_stage(index: int, facts: Mapping[str, Any], now: datetime,
                 sha: str, before_mute: Mapping[str, Any] | None) -> bool:
    if not isinstance(facts, Mapping) or not _recent(facts.get("observed_at"), now):
        return False
    if any(facts.get(k) is not True for k in _TRUE.get(index, ())):
        return False
    if any(facts.get(k) is not False for k in _FALSE.get(index, ())):
        return False
    if index == 0:
        return (facts.get("guardian_state") == "SLEEPING"
                and facts.get("observed_head") == sha
                and _bounded(facts.get("quiet_seconds"), 120, 3600)
                and type(facts.get("aplay_count")) is int
                and facts["aplay_count"] == 0)
    if index == 1:
        return (_bounded(facts.get("volume_pct"), 0, 0)
                and _bounded(facts.get("pcm_pct"), 0, 0)
                and _bounded(facts.get("previous_volume_pct"), 0, 100)
                and _bounded(facts.get("previous_pcm_pct"), 0, 100))
    if index == 2:
        return _bounded(facts.get("pcm_pct"), 0, 0)
    if index in (3, 4, 5, 6, 7):
        return (facts.get("legacy_ok") is True and
                _bounded(facts.get("legacy_secs"), 0, 600) and
                isinstance(facts.get("legacy_key"), str))
    if index == 8:
        return (facts.get("legacy_ok") is True and
                _bounded(facts.get("legacy_secs"), 0, 600) and
                facts.get("guardian_state") == "SLEEPING" and
                facts.get("observed_head") == sha and
                facts.get("injection_enabled") is True)
    if index == 9:
        return facts.get("observed_head") == sha
    if index == 10:
        return (before_mute is not None
                and _bounded(facts.get("volume_pct"), 0, 100)
                and _bounded(facts.get("pcm_pct"), 0, 100)
                and facts.get("volume_pct") == before_mute.get("previous_volume_pct")
                and _bounded(facts.get("target_pcm_pct"), 0, 100)
                and facts.get("target_pcm_pct") == before_mute.get("previous_pcm_pct")
                and facts.get("pcm_pct") == facts.get("target_pcm_pct"))
    return False


def parse_six_stage_report(raw: object) -> tuple[dict[str, Any], ...]:
    """Parse the actual legacy e2e.py result keys; never trust all_pass alone."""
    if not isinstance(raw, dict) or not isinstance(raw.get("stages"), dict):
        raise ValueError("legacy report has no stage map")
    stages = raw["stages"]
    q2 = [name for name in stages if isinstance(name, str) and _Q2.fullmatch(name)]
    if len(q2) != 1 or len(stages) != 6:
        raise ValueError("legacy report does not contain six unique stages")
    ordered = ("1_wake", "2_connect", "3_q1_paris", q2[0],
               "5_hold_no_drop", "6_close_clean")
    if set(stages) != set(ordered):
        raise ValueError("legacy stage names are unknown/missing")
    result = []
    for name in ordered:
        info = stages[name]
        if not isinstance(info, dict) or type(info.get("ok")) is not bool:
            raise ValueError("legacy stage lacks explicit boolean PASS/FAIL")
        if not _bounded(info.get("secs"), 0, 600):
            raise ValueError("legacy stage timing absent/unbounded")
        result.append({"key": name, "ok": info["ok"], "secs": info["secs"]})
    if type(raw.get("all_pass")) is not bool:
        raise ValueError("legacy overall result missing")
    if raw["all_pass"] != all(item["ok"] for item in result):
        raise ValueError("legacy overall result contradicts individual stages")
    return tuple(result)


class SyntheticAdapter(Protocol):
    """No live implementation shipped. Fakes require explicit synthetic tag."""
    synthetic_evidence_only: bool

    def quiet_preflight(self) -> Mapping[str, Any]: ...
    def silent_mute(self) -> Mapping[str, Any]: ...
    def injection_on(self) -> Mapping[str, Any]: ...
    def legacy_six(self) -> Mapping[str, Any]: ...
    def post_close_and_sleep(self) -> Mapping[str, Any]: ...
    def volume_restore(self) -> Mapping[str, Any]: ...
    def injection_off(self) -> Mapping[str, Any]: ...


class _Halt(Exception):
    """Signal a fail-closed abort while retaining the finally cleanup path."""


def run_synthetic(adapter: SyntheticAdapter, *, expected_head: str, run_id: str,
                  clock: Callable[[], datetime] | None = None) -> RunReport:
    """Execute only synthetic callbacks; no live CLI, robot adapter or I/O.

    A failed or missing proof halts further test injection/conversation stages.
    Volume restore runs FIRST during cleanup, then injection off, matching the
    original silent215.sh EXIT trap, even if either cleanup operation fails.
    """
    if getattr(adapter, "synthetic_evidence_only", None) is not True:
        raise PermissionError("hardware execution is not implemented/authorized")
    if not _SHA.fullmatch(expected_head):
        raise ValueError("expected_head must be a 40-character lowercase Git SHA")
    if not _RUN_ID.fullmatch(run_id):
        raise ValueError("run_id must be a short safe identifier")
    now = clock or (lambda: datetime.now(timezone.utc))
    started = time.monotonic()
    stages = [StageEvidence(name, "not_run") for name in STAGES]
    cleanup_order: list[str] = []
    cleanup_failures: list[str] = []
    muted_attempted = False
    injection_attempted = False
    previous_mute: Mapping[str, Any] | None = None
    abort_reason: str | None = None
    legacy_digest: str | None = None

    def mark(index: int, facts: Mapping[str, Any]) -> bool:
        valid = _valid_stage(index, facts, now(), expected_head, previous_mute)
        allow = _SAFE_FIELDS.get(
            index, ("legacy_ok", "legacy_secs", "legacy_key"))
        clean = {"observed_at": facts.get("observed_at")}
        clean.update({key: facts[key] for key in allow if key in facts})
        # Invalid evidence may carry untrusted strings under an allowed key
        # (e.g. observed_head="Bearer ..."). Discard the *entire* failed
        # payload rather than reflecting those values into the report.
        stages[index] = StageEvidence(
            STAGES[index], "passed" if valid else "failed",
            clean if valid else {},
            "" if valid else "invalid, incomplete or stale evidence")
        return valid

    def observe(index: int, callback: Callable[[], Mapping[str, Any]]) -> bool:
        nonlocal abort_reason
        try:
            facts = callback()
            if not isinstance(facts, Mapping):
                raise ValueError("probe did not return a mapping")
            if not mark(index, facts):
                if abort_reason is None:
                    abort_reason = STAGES[index] + ":invalid-evidence"
                return False
            return True
        except BaseException as error:
            # Simulated Ctrl-C/SystemExit is also an aborted probe, not a
            # reason to skip the next cleanup attempt. A hard process kill
            # cannot be handled and needs a separate real watchdog.
            # No exception.message: it may contain private audio/URLs/secrets.
            stages[index] = StageEvidence(STAGES[index], "failed", {},
                                          "probe-error:" + type(error).__name__)
            if abort_reason is None:
                abort_reason = STAGES[index] + ":probe-error"
            return False

    try:
        if not observe(0, adapter.quiet_preflight):
            raise _Halt
        muted_attempted = True  # May partially mute before throwing.
        if not observe(1, adapter.silent_mute):
            raise _Halt
        previous_mute = stages[1].facts
        injection_attempted = True  # May partially inject before throwing.
        if not observe(2, adapter.injection_on):
            raise _Halt
        try:
            raw = adapter.legacy_six()
            legacy = parse_six_stage_report(raw)
            legacy_digest = hashlib.sha256(
                json.dumps(raw, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()
        except BaseException as error:
            stages[3] = StageEvidence(STAGES[3], "failed", {},
                                      "invalid-legacy:" + type(error).__name__)
            if abort_reason is None:
                abort_reason = "legacy-report-invalid"
            raise _Halt from error
        for index, item in enumerate(legacy[:5], 3):
            facts = {"observed_at": now().isoformat(),
                     "legacy_ok": item["ok"], "legacy_secs": item["secs"],
                     "legacy_key": item["key"]}
            if not mark(index, facts):
                abort_reason = STAGES[index] + ":legacy-failed"
                raise _Halt
        try:
            post = adapter.post_close_and_sleep()
            if not isinstance(post, Mapping):
                raise ValueError("post-close proof missing")
            data = dict(post)
            data.update({"legacy_ok": legacy[5]["ok"],
                         "legacy_secs": legacy[5]["secs"],
                         "legacy_key": legacy[5]["key"]})
            if not mark(8, data):
                abort_reason = STAGES[8] + ":teardown-unverified"
        except BaseException as error:
            stages[8] = StageEvidence(STAGES[8], "failed", {},
                                      "post-close-error:" + type(error).__name__)
            if abort_reason is None:
                abort_reason = STAGES[8] + ":probe-error"
    except _Halt:
        pass
    finally:
        if muted_attempted:
            cleanup_order.append("volume_restore")
            restored = observe(10, adapter.volume_restore)
            if not restored:
                cleanup_failures.append("volume_restore")
        if injection_attempted:
            cleanup_order.append("injection_off")
            removed = observe(9, adapter.injection_off)
            if not removed:
                cleanup_failures.append("injection_off")

    all_pass = (abort_reason is None and
                all(stage.status == "passed" for stage in stages) and
                time.monotonic() - started <= _MAX_RUN_S)
    if not all_pass and abort_reason is None:
        abort_reason = "missing-stage-or-exceeded-runtime"
    return RunReport(
        mode="synthetic", run_id=run_id, head_sha=expected_head,
        stages=tuple(stages), all_pass=all_pass,
        cleanup_order=tuple(cleanup_order),
        cleanup_failures=tuple(cleanup_failures),
        legacy_sha256=legacy_digest, abort_reason=abort_reason,
    )


def check_three_consecutive(reports: list[RunReport]) -> bool:
    """Never certify simulated passes as real-robot acceptance evidence."""
    return False
