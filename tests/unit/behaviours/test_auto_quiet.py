"""Contract tests for M50.2 — auto-quiet controller.

Drive `AutoQuietController.tick(now=...)` directly with synthetic ambient
files instead of spinning up the daemon thread — each test pins one
decision branch. The thread plumbing is exercised by a single smoke
test at the end.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import auto_quiet as aq_mod
from reachy_subconscious_expression_app import notifications as notif_mod
from reachy_subconscious_expression_app.behaviours.auto_quiet import (
    AutoQuietController,
    read_quiet_source,
    record_quiet_source,
)


# ---- fixtures -----------------------------------------------------------

@pytest.fixture
def ambient_file(tmp_path, monkeypatch):
    """Per-test ambient-noise file path. Returns the Path; tests write
    payloads with `_write_ambient(...)`."""
    p = tmp_path / "reachy-ambient-noise.json"
    monkeypatch.setattr(aq_mod, "AMBIENT_NOISE_FILE", p)
    return p


@pytest.fixture
def quiet_source_file(tmp_path, monkeypatch):
    """Per-test quiet-source file path; isolates from /tmp."""
    p = tmp_path / "reachy-quiet-source.json"
    monkeypatch.setattr(aq_mod, "QUIET_SOURCE_FILE", p)
    return p


@pytest.fixture(autouse=True)
def _isolate_history_file(tmp_path, monkeypatch):
    """Always isolate the M50.3 history JSONL to a tmp path so tests
    never accumulate rows into the real /tmp file."""
    p = tmp_path / "reachy-auto-quiet-history.jsonl"
    monkeypatch.setattr(aq_mod, "AUTO_QUIET_HISTORY_FILE", p)
    return p


@pytest.fixture
def quiet_file(tmp_path, monkeypatch):
    """Per-test quiet-mode file path; isolates the M20.8 file too."""
    p = tmp_path / "reachy-quiet-until"
    monkeypatch.setattr(notif_mod, "QUIET_FILE", p)
    return p


def _write_ambient(
    path: Path,
    rms_5min_avg: float,
    *,
    loud_threshold: float = 0.30,
    mtime: float | None = None,
    extra: dict | None = None,
) -> None:
    """Write a minimal ambient-noise payload. By default the mtime is
    forced to the current wall-clock so tests passing a synthetic
    `now=t0+N` still see the file as fresh (the controller's freshness
    check compares mtime to the tick's `now`). Pass an explicit `mtime`
    to simulate stale data."""
    payload = {
        "ts": time.time(),
        "rms_now": rms_5min_avg,
        "rms_5min_avg": rms_5min_avg,
        "rms_30min_avg": rms_5min_avg,
        "classification": "loud" if rms_5min_avg > loud_threshold else "normal",
        "samples_n": 60,
        "suppressed": False,
        "thresholds": {
            "silent": 0.01, "quiet": 0.05, "normal": 0.15, "loud": loud_threshold,
        },
    }
    if extra:
        payload.update(extra)
    path.write_text(json.dumps(payload))
    # If the caller wants to simulate a "fresh-at-now=T" file under a
    # tick(now=T+offset) where the controller compares now-mtime, set
    # mtime to T+offset to keep the file in the freshness window.
    if mtime is not None:
        os.utime(path, (mtime, mtime))


# ---- decision-branch tests ---------------------------------------------

def test_disabled_via_env(ambient_file, quiet_source_file, quiet_file):
    """REACHY_AUTO_QUIET_ON_NOISE=0 → never activates, regardless of loudness."""
    _write_ambient(ambient_file, rms_5min_avg=0.95)
    ctrl = AutoQuietController(enabled=False, sustained_s=300)
    now = time.time()
    # Even after sustained_s, disabled controller never activates.
    assert ctrl.tick(now=now) == "disabled"
    assert ctrl.tick(now=now + 1000) == "disabled"
    assert notif_mod.quiet_mode_until() is None


def test_sustained_loud_activates(ambient_file, quiet_source_file, quiet_file):
    """rms_5min_avg above threshold for > sustained_s → set_quiet_window fires."""
    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.50, loud_threshold=0.30, mtime=t0)
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    # First tick: starts the streak; not yet sustained.
    r1 = ctrl.tick(now=t0)
    assert r1.startswith("building")
    assert notif_mod.quiet_mode_until() is None

    # Re-stamp ambient mtime to align with the synthetic tick time.
    _write_ambient(
        ambient_file, rms_5min_avg=0.50, loud_threshold=0.30, mtime=t0 + 301,
    )
    # Second tick at +301s: streak crossed sustained_s → activate.
    r2 = ctrl.tick(now=t0 + 301)
    assert r2 == "activated"
    until = notif_mod.quiet_mode_until()
    assert until is not None
    # set_quiet_window uses wall-clock, not the synthetic tick time.
    # So `until` lands ~window_s past real-now.
    assert until - time.time() == pytest.approx(1800, abs=5)


def test_not_yet_sustained(ambient_file, quiet_source_file, quiet_file):
    """Above threshold for only 60s (< sustained_s=300) → no activation."""
    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0)
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    assert ctrl.tick(now=t0).startswith("building")
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 60)
    assert ctrl.tick(now=t0 + 60).startswith("building")
    assert notif_mod.quiet_mode_until() is None


def test_cooldown_blocks_after_manual_toggle(
    ambient_file, quiet_source_file, quiet_file,
):
    """User manually toggled 30 min ago → no activation even if sustained."""
    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0)
    # User toggled 30 min ago, well inside the 1h cooldown.
    record_quiet_source("manual", now=t0 - 1800)

    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    # Build the streak then cross sustained_s.
    assert ctrl.tick(now=t0).startswith("building")
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 301)
    r = ctrl.tick(now=t0 + 301)
    assert r == "cooldown-manual"
    assert notif_mod.quiet_mode_until() is None


def test_cooldown_expired_activates(ambient_file, quiet_source_file, quiet_file):
    """User toggled 61+ min ago → cooldown expired → activates as normal."""
    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0)
    # 61 min ago > 60 min cooldown.
    record_quiet_source("manual", now=t0 - 3700)

    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    assert ctrl.tick(now=t0).startswith("building")
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 301)
    assert ctrl.tick(now=t0 + 301) == "activated"
    assert notif_mod.quiet_mode_until() is not None


def test_stale_ambient_file_noop(ambient_file, quiet_source_file, quiet_file):
    """mtime > stale_after_s → controller treats as no-op (no activation)."""
    _write_ambient(ambient_file, rms_5min_avg=0.95)
    # Force mtime way old.
    old_mtime = time.time() - 600  # 10 min old
    os.utime(ambient_file, (old_mtime, old_mtime))

    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    assert ctrl.tick(now=time.time()) == "stale"
    assert notif_mod.quiet_mode_until() is None


def test_missing_ambient_file_noop(ambient_file, quiet_source_file, quiet_file):
    """Ambient file doesn't exist → no-op."""
    # ambient_file fixture points at a path but we deliberately don't create it.
    assert not ambient_file.exists()
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    assert ctrl.tick(now=time.time()) == "no-ambient-file"
    assert notif_mod.quiet_mode_until() is None


def test_wont_shorten_longer_quiet_window(
    ambient_file, quiet_source_file, quiet_file,
):
    """User set a 2h quiet window manually; sustained loud should NOT shorten it."""
    # User set quiet for 2 hours.
    notif_mod.set_quiet_window(7200)
    long_until = notif_mod.quiet_mode_until()
    assert long_until is not None

    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0)
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=0, window_s=1800,
        stale_after_s=60,
    )
    assert ctrl.tick(now=t0).startswith("building")
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 301)
    r = ctrl.tick(now=t0 + 301)
    assert r == "already-longer"
    # Original 2h window preserved (within float jitter).
    assert notif_mod.quiet_mode_until() == pytest.approx(long_until, abs=1.0)


def test_quiet_source_file_shape_after_auto_activation(
    ambient_file, quiet_source_file, quiet_file,
):
    """After auto-activation, /tmp/reachy-quiet-source.json has the spec'd shape."""
    t0 = time.time()
    _write_ambient(
        ambient_file, rms_5min_avg=0.42, loud_threshold=0.30, mtime=t0,
    )
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    ctrl.tick(now=t0)
    _write_ambient(
        ambient_file, rms_5min_avg=0.42, loud_threshold=0.30, mtime=t0 + 301,
    )
    assert ctrl.tick(now=t0 + 301) == "activated"

    src = read_quiet_source()
    assert src is not None
    assert src["source"] == "ambient-noise-auto"
    assert src["set_at"] == pytest.approx(t0 + 301, abs=1.0)
    assert src["rms_avg_at_trigger"] == pytest.approx(0.42, abs=0.001)


def test_below_threshold_resets_streak(
    ambient_file, quiet_source_file, quiet_file,
):
    """Going below threshold mid-streak resets the streak — no activation."""
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    t0 = time.time()

    # Build 200s of streak.
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0)
    ctrl.tick(now=t0)
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 200)
    assert ctrl.tick(now=t0 + 200).startswith("building")

    # Room quiets down.
    _write_ambient(ambient_file, rms_5min_avg=0.10, mtime=t0 + 250)
    assert ctrl.tick(now=t0 + 250) == "below"

    # Even at t0 + 350 (would have been sustained), loud-but-no-prior-streak
    # has only ~50s elapsed since the new first_loud_at.
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 300)
    ctrl.tick(now=t0 + 300)  # restart streak
    _write_ambient(ambient_file, rms_5min_avg=0.50, mtime=t0 + 350)
    r = ctrl.tick(now=t0 + 350)
    assert r.startswith("building")
    assert notif_mod.quiet_mode_until() is None


def test_webui_post_notify_quiet_records_manual(quiet_source_file, quiet_file):
    """POST /notify/quiet writes source="manual" to the source-tracker file."""
    # Import inside the test so the module-level patches above are in effect.
    from reachy_subconscious_expression_app.webui import server

    client = TestClient(server.app)
    r = client.post("/notify/quiet", json={"seconds": 1800})
    assert r.status_code == 200
    assert r.json()["ok"] is True

    src = read_quiet_source()
    assert src is not None
    assert src["source"] == "manual"
    # set_at should be ~now
    assert src["set_at"] == pytest.approx(time.time(), abs=2.0)


def test_webui_delete_notify_quiet_records_manual(quiet_source_file, quiet_file):
    """DELETE /notify/quiet ALSO writes source="manual" (cooldown signal)."""
    from reachy_subconscious_expression_app.webui import server

    client = TestClient(server.app)
    # First enable to have something to clear; that already records manual,
    # so overwrite the file to a fresh state for the delete-only assertion.
    notif_mod.set_quiet_window(1800)
    quiet_source_file.unlink(missing_ok=True)

    r = client.delete("/notify/quiet")
    assert r.status_code == 200
    src = read_quiet_source()
    assert src is not None
    assert src["source"] == "manual"


def test_history_file_appended_on_activation(
    ambient_file, quiet_source_file, quiet_file, _isolate_history_file,
):
    """Each auto-activation appends one JSON line to the M50.3 history file."""
    t0 = time.time()
    _write_ambient(ambient_file, rms_5min_avg=0.55, mtime=t0)
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    ctrl.tick(now=t0)
    _write_ambient(ambient_file, rms_5min_avg=0.55, mtime=t0 + 301)
    assert ctrl.tick(now=t0 + 301) == "activated"

    assert _isolate_history_file.exists()
    rows = [
        json.loads(line)
        for line in _isolate_history_file.read_text().splitlines()
        if line.strip()
    ]
    assert len(rows) == 1
    row = rows[0]
    assert row["ts"] == pytest.approx(t0 + 301, abs=1.0)
    assert row["rms_avg_at_trigger"] == pytest.approx(0.55, abs=0.001)
    assert row["duration_s"] == 1800.0
    assert row["classification"] == "loud"


# ---- orphan source-row bug regression -----------------------------------

def test_set_quiet_window_failure_restores_prior_source_row(
    ambient_file, quiet_source_file, quiet_file, monkeypatch,
):
    """If set_quiet_window raises after we stamped "ambient-noise-auto", the
    prior source row (e.g. "manual") must be restored so the cooldown guard
    isn't silently erased."""
    t0 = time.time()

    # Pre-seed a "manual" source that is PAST the cooldown window (cooldown_s=60
    # and source set 120s ago), so the controller reaches the activation path.
    record_quiet_source("manual", now=t0 - 120)

    def boom(seconds):
        raise RuntimeError("notification queue broken")

    # set_quiet_window is a lazy local import inside tick(); patch via notif_mod
    monkeypatch.setattr(notif_mod, "set_quiet_window", boom)

    ctrl = AutoQuietController(
        enabled=True, sustained_s=1, cooldown_s=60, window_s=1800,
        stale_after_s=60,
    )
    _write_ambient(ambient_file, rms_5min_avg=0.60, mtime=t0)
    ctrl.tick(now=t0)       # prime streak
    r = ctrl.tick(now=t0 + 2)  # sustained, tries to activate
    assert r == "activate-failed"

    # Source file must be back to "manual", NOT "ambient-noise-auto"
    src = read_quiet_source()
    assert src is not None
    assert src["source"] == "manual"


def test_set_quiet_window_failure_with_no_prior_source_removes_file(
    ambient_file, quiet_source_file, quiet_file, monkeypatch,
):
    """When there was no prior source row and activation fails, the file
    written during the attempt should be removed (no orphan row)."""
    t0 = time.time()

    def boom(seconds):
        raise RuntimeError("activation failed")

    monkeypatch.setattr(notif_mod, "set_quiet_window", boom)

    ctrl = AutoQuietController(
        enabled=True, sustained_s=1, cooldown_s=3600, window_s=1800,
        stale_after_s=60,
    )
    _write_ambient(ambient_file, rms_5min_avg=0.60, mtime=t0)
    ctrl.tick(now=t0)
    r = ctrl.tick(now=t0 + 2)
    assert r == "activate-failed"

    # No orphan row should remain
    assert not quiet_source_file.exists()


# ---- thread plumbing smoke test ----------------------------------------

def test_run_loop_is_daemon_and_stops(
    ambient_file, quiet_source_file, quiet_file,
):
    """start() returns a daemon thread; stop() unblocks the loop."""
    ctrl = AutoQuietController(
        enabled=True, sustained_s=300, cooldown_s=3600, window_s=1800,
        stale_after_s=60, poll_s=0.05,
    )
    t = ctrl.start()
    try:
        assert t.is_alive()
        assert t.daemon is True
    finally:
        ctrl.stop()
        t.join(timeout=2.0)
    assert not t.is_alive()
