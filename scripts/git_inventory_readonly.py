#!/usr/bin/env python3
"""Read-only Git inventory for issue #227.

Prints a branch / stash / worktree DAG register plus unique commits and a
last-active-use approximation, WITHOUT mutating the repository. When run by the
owner on the robot it captures the real SHAs that the reconciliation register
(``docs/GIT_RECONCILIATION_REGISTER_227.md``) needs refreshed before any
recovery action.

Only read-only git subcommands are ever invoked (rev-parse, for-each-ref,
worktree list, stash list, log, status, ls-files, reflog, rev-list, cat-file).
It never runs stash pop/apply/drop, worktree add/remove/prune, reset, checkout,
clean, add, commit, gc, fetch, pull or push, and it never prints file contents.

Usage:
    python3 scripts/git_inventory_readonly.py [--repo PATH] [--json OUTFILE]
                                              [--max-file-bytes N] [--no-color]

Exit codes: 0 ok, 2 usage / not-a-git-repo / JSON target already exists.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

# Subcommands this tool is allowed to run. Anything else is a programming error.
_READONLY = {
    "rev-parse",
    "for-each-ref",
    "worktree",
    "stash",
    "log",
    "status",
    "ls-files",
    "reflog",
    "rev-list",
    "cat-file",
}

_DEFAULT_MAX_FILE_BYTES = 50 * 1024 * 1024


class NotARepo(Exception):
    """Raised when --repo is not inside a Git work tree."""


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess:
    """Run a single read-only git command; never raises on non-zero exit."""
    if not args or args[0] not in _READONLY:
        raise RuntimeError(f"refusing non-read-only git subcommand: {args[:1]}")
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=False,
    )


def _out(proc: subprocess.CompletedProcess) -> str:
    return proc.stdout.strip()


def _ensure_repo(repo: Path) -> None:
    proc = _git(repo, "rev-parse", "--is-inside-work-tree")
    if proc.returncode != 0 or _out(proc) != "true":
        raise NotARepo(f"not a git work tree: {repo}")


def _head(repo: Path) -> str:
    return _out(_git(repo, "rev-parse", "HEAD"))


def _base_ref(repo: Path) -> str | None:
    """Best remote base for unique-commit math, or None if absent."""
    for candidate in ("origin/master", "origin/main"):
        proc = _git(repo, "rev-parse", "--verify", "--quiet", candidate)
        if proc.returncode == 0 and _out(proc):
            return candidate
    return None


def _unique_commits(repo: Path, ref: str, base: str | None) -> list[str]:
    args = ["log", "--oneline", ref]
    if base:
        args += ["--not", f"--remotes={base.split('/')[0]}"]
    proc = _git(repo, *args)
    if proc.returncode != 0:
        return []
    return [ln for ln in _out(proc).splitlines() if ln]


def _last_commit_iso(repo: Path, ref: str) -> str:
    return _out(_git(repo, "log", "-1", "--format=%cI", ref))


def _last_reflog_iso(repo: Path, ref: str) -> str:
    proc = _git(repo, "reflog", "show", "--format=%cI", "-n", "1", ref)
    if proc.returncode != 0:
        return ""
    return _out(proc)


def collect_branches(repo: Path, base: str | None) -> list[dict]:
    proc = _git(
        repo,
        "for-each-ref",
        "--format=%(refname)%09%(objectname)%09%(upstream)",
        "refs/heads",
        "refs/remotes",
    )
    branches = []
    for line in _out(proc).splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        refname, sha = parts[0], parts[1]
        upstream = parts[2] if len(parts) > 2 else ""
        last_commit = _last_commit_iso(repo, refname)
        last_reflog = _last_reflog_iso(repo, refname)
        branches.append(
            {
                "ref": refname,
                "sha": sha,
                "upstream": upstream,
                "unique_commits": _unique_commits(repo, refname, base),
                "last_commit": last_commit,
                "last_reflog": last_reflog,
                "last_active_use": max(last_commit, last_reflog),
            }
        )
    return branches


def collect_stashes(repo: Path) -> list[dict]:
    proc = _git(
        repo, "stash", "list", "--format=%gd%x09%H%x09%cs%x09%s"
    )
    stashes = []
    for line in _out(proc).splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        stashes.append(
            {
                "ref": parts[0],
                "sha": parts[1],
                "date": parts[2] if len(parts) > 2 else "",
                "subject": parts[3] if len(parts) > 3 else "",
                "warning": "DO NOT pop/drop until proven recoverable",
            }
        )
    return stashes


def _classify_worktree(path: str) -> str:
    name = path.lower()
    if "reachy-e2e" in name or "e2e" in name:
        return "e2e"
    if "recovery" in name or "backup" in name:
        return "backup"
    if "boot" in name:
        return "boot"
    return "linked"


def collect_worktrees(repo: Path) -> list[dict]:
    proc = _git(repo, "worktree", "list", "--porcelain")
    worktrees = []
    current: dict = {}
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            if current:
                worktrees.append(current)
            current = {"path": line[len("worktree "):], "head": "", "branch": "", "detached": False, "locked": False, "prunable": False}
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD "):]
        elif line.startswith("branch "):
            current["branch"] = line[len("branch "):].replace("refs/heads/", "")
        elif line == "detached":
            current["detached"] = True
        elif line.startswith("locked"):
            current["locked"] = True
        elif line.startswith("prunable"):
            current["prunable"] = True
    if current:
        worktrees.append(current)
    for wt in worktrees:
        wt["purpose"] = "canonical" if wt["path"] == str(repo) else _classify_worktree(wt["path"])
    return worktrees


def collect_dirty(repo: Path, max_bytes: int) -> dict:
    status = _git(repo, "status", "--porcelain=v1")
    entries = []
    oversized = []
    for line in status.stdout.splitlines():
        if not line.strip():
            continue
        path = line[3:] if len(line) > 3 else line
        size = None
        try:
            size = (repo / path).stat().st_size
        except OSError:
            size = None
        entries.append({"line": line, "path": path, "bytes": size})
        if size is not None and size > max_bytes:
            oversized.append({"path": path, "bytes": size})
    untracked = _git(repo, "ls-files", "--others", "--exclude-standard")
    return {
        "modified_or_staged": entries,
        "untracked": [ln for ln in _out(untracked).splitlines() if ln],
        "oversized": oversized,
        "max_file_bytes": max_bytes,
    }


def build_report(repo: Path, max_bytes: int) -> dict:
    _ensure_repo(repo)
    base = _base_ref(repo)
    return {
        "repo": str(repo),
        "head": _head(repo),
        "base": base,
        "branches": collect_branches(repo, base),
        "stashes": collect_stashes(repo),
        "worktrees": collect_worktrees(repo),
        "dirty": collect_dirty(repo, max_bytes),
        "warnings": [
            "Read-only inventory. SHAs must be refreshed on the robot before any action.",
            "Never pop/drop stashes or remove worktrees until separately authorized.",
        ],
    }


def render_human(report: dict) -> str:
    lines = []
    lines.append(f"# Git inventory (read-only) — {report['repo']}")
    lines.append(f"HEAD: {report['head']}  base: {report['base']}")
    lines.append("")
    lines.append("## Branches")
    for b in report["branches"]:
        uniq = len(b["unique_commits"])
        lines.append(
            f"- {b['ref']} @ {b['sha'][:12]}  unique={uniq}  "
            f"last_active={b['last_active_use'] or '?'}"
        )
    lines.append("")
    lines.append("## Stashes (DO NOT pop/drop)")
    if not report["stashes"]:
        lines.append("- (none)")
    for s in report["stashes"]:
        lines.append(f"- {s['ref']} @ {s['sha'][:12]}  {s['date']}  {s['subject']}")
    lines.append("")
    lines.append("## Worktrees")
    for w in report["worktrees"]:
        kind = "detached" if w["detached"] else (w["branch"] or "?")
        flags = []
        if w["locked"]:
            flags.append("locked")
        if w["prunable"]:
            flags.append("prunable")
        lines.append(
            f"- {w['path']}  HEAD={w['head'][:12]}  {kind}  "
            f"purpose={w['purpose']}  {' '.join(flags)}".rstrip()
        )
    lines.append("")
    lines.append("## Dirty / untracked")
    d = report["dirty"]
    lines.append(f"- modified/staged: {len(d['modified_or_staged'])}")
    lines.append(f"- untracked: {len(d['untracked'])}")
    for o in d["oversized"]:
        lines.append(f"- OVERSIZE {o['bytes']} bytes: {o['path']}")
    lines.append("")
    for w in report["warnings"]:
        lines.append(f"WARNING: {w}")
    return "\n".join(lines)


def _write_json_exclusive(path: Path, report: dict) -> None:
    """Write JSON to a NEW file (O_EXCL, 0600); never overwrite."""
    data = (json.dumps(report, indent=2, sort_keys=True) + "\n").encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, data)
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only Git inventory (#227).")
    parser.add_argument("--repo", default=".", help="repository path (default: cwd)")
    parser.add_argument("--json", dest="json_out", default=None, help="write JSON to a NEW file")
    parser.add_argument("--max-file-bytes", type=int, default=_DEFAULT_MAX_FILE_BYTES)
    parser.add_argument("--no-color", action="store_true")
    args = parser.parse_args(argv)

    repo = Path(args.repo).resolve()
    try:
        report = build_report(repo, args.max_file_bytes)
    except NotARepo as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    print(render_human(report))
    if args.json_out:
        out = Path(args.json_out)
        try:
            _write_json_exclusive(out, report)
        except FileExistsError:
            print(f"error: refusing to overwrite existing file: {out}", file=sys.stderr)
            return 2
        print(f"\nJSON written to {out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())