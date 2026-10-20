"""Issue #88 — ``state_dir()`` must mkdir once and cache the path.

The wake-word listener used to call this on every model on every audio
block (via ``realtime_guard.arm_status`` → ``persistent_path``). ``mkdir``
on an already-existing XDG dir is still a syscall; doing it hundreds of
times a second showed up in on-robot py-spy. These tests never touch the
operator's real state dir (``XDG_STATE_HOME`` is redirected by the
suite-wide fixture).
"""

from __future__ import annotations

from pathlib import Path

from reachy_subconscious_expression_app.core import state_paths


def _reset() -> None:
    reset = getattr(state_paths, "_reset_for_tests", None)
    if reset is not None:
        reset()


def _count_mkdirs(monkeypatch) -> dict[str, int]:
    hits = {"n": 0}
    real = Path.mkdir

    def counting(self, *a, **k):
        hits["n"] += 1
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "mkdir", counting)
    return hits


def test_state_dir_mkdirs_once_for_same_xdg_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg"))
    _reset()
    hits = _count_mkdirs(monkeypatch)

    first = state_paths.state_dir()
    after_first = hits["n"]
    second = state_paths.state_dir()
    third = state_paths.state_dir()

    assert first == second == third
    assert first == tmp_path / "xdg" / "reachy"
    assert first.is_dir()
    assert after_first >= 1
    # parents=True may mkdir the XDG home *and* ``reachy`` on the first
    # call; later calls must not touch the filesystem again.
    assert hits["n"] == after_first


def test_state_dir_recaches_when_xdg_home_changes(monkeypatch, tmp_path):
    first_home = tmp_path / "xdg-a"
    second_home = tmp_path / "xdg-b"
    monkeypatch.setenv("XDG_STATE_HOME", str(first_home))
    _reset()
    hits = _count_mkdirs(monkeypatch)

    a = state_paths.state_dir()
    after_a = hits["n"]
    assert a == first_home / "reachy"
    state_paths.state_dir()
    assert hits["n"] == after_a

    monkeypatch.setenv("XDG_STATE_HOME", str(second_home))
    b = state_paths.state_dir()
    after_b = hits["n"]
    b2 = state_paths.state_dir()

    assert b == second_home / "reachy"
    assert b != a
    assert b == b2
    assert after_b > after_a
    assert hits["n"] == after_b
