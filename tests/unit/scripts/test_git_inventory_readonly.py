"""Tests for scripts/git_inventory_readonly.py — offline, hermetic, read-only.

Builds a throwaway Git repo in tmp_path and asserts the inventory script never
mutates it (HEAD / index / refs unchanged) while still printing the expected
sections. Covers issue #227.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT = REPO_ROOT / "scripts" / "git_inventory_readonly.py"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )


def run_script(*args: str) -> tuple[int, str]:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        capture_output=True,
        text=True,
    )
    return result.returncode, result.stdout + result.stderr


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "user.email", "test@example.com")
    _git(r, "config", "user.name", "Test")
    _git(r, "config", "commit.gpgsign", "false")
    (r / "a.txt").write_text("one\n")
    _git(r, "add", "a.txt")
    _git(r, "commit", "-q", "-m", "initial")
    # A second branch with a unique commit.
    _git(r, "checkout", "-q", "-b", "feature/x")
    (r / "b.txt").write_text("two\n")
    _git(r, "add", "b.txt")
    _git(r, "commit", "-q", "-m", "feature commit")
    _git(r, "checkout", "-q", "-")
    # A stash entry.
    (r / "a.txt").write_text("dirty\n")
    _git(r, "stash", "-q")
    # A linked worktree.
    _git(r, "worktree", "add", "-q", str(tmp_path / "linked"), "feature/x")
    return r


def _snapshot(repo: Path) -> tuple[str, str, str]:
    head = _git(repo, "rev-parse", "HEAD").stdout.strip()
    status = _git(repo, "status", "--porcelain=v1").stdout
    refs = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)").stdout
    return head, status, refs


def test_inventory_is_read_only_and_reports_sections(repo: Path):
    before = _snapshot(repo)
    rc, out = run_script("--repo", str(repo))
    after = _snapshot(repo)

    assert rc == 0, out
    assert "## Branches" in out
    assert "## Stashes" in out
    assert "## Worktrees" in out
    assert "feature/x" in out
    # No mutation of HEAD, index or refs.
    assert before == after


def test_json_output_is_exclusive_and_0600(repo: Path):
    target = repo.parent / "inventory.json"
    rc, out = run_script("--repo", str(repo), "--json", str(target))
    assert rc == 0, out
    assert target.is_file()
    # Created 0600 (owner rw only).
    assert (target.stat().st_mode & 0o777) == 0o600
    # A second run must refuse to overwrite (O_EXCL).
    rc2, out2 = run_script("--repo", str(repo), "--json", str(target))
    assert rc2 == 2
    assert "refusing to overwrite" in out2


def test_non_repo_exits_2(tmp_path: Path):
    plain = tmp_path / "plain"
    plain.mkdir()
    rc, out = run_script("--repo", str(plain))
    assert rc == 2
    assert "not a git work tree" in out