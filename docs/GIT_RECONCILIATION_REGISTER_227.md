# Git reconciliation register — issue #227

**Status: TEMPLATE — every SHA below is a PLACEHOLDER.** The physical Reachy is
unreachable, so no live branch, stash or worktree state has been read. **Refresh
this register on the robot with `scripts/git_inventory_readonly.py` before any
recovery action.** Acting on stale SHAs is the primary risk this issue guards
against.

This register is read-only. It is not authorization to delete worktrees, pop or
drop the shared stash, force-push, bulk-upload artifacts, or merge safety PRs.

## How to refresh (owner, on the robot)

~~~bash
python3 scripts/git_inventory_readonly.py --repo ~/reachy-subconscious-expression-app
# add --json /path/on/robot/register.json to capture a 0600 snapshot (new file only)
~~~

The script only runs read-only git subcommands and never prints file contents.
Copy the refreshed values into the tables below, then proceed under separate
authorization.

## Table 1 — Local and remote branches

| Ref | Exact SHA | Upstream | Ahead/behind vs origin/master | Unique commits | Last commit (ISO) | Last active use | PR | Status |
|-----|-----------|----------|-------------------------------|----------------|-------------------|-----------------|----|--------|
| `master` | `PLACEHOLDER` | `origin/master` | ? | ? | ? | ? | — | protected |
| `feat/lab-live-wire` | `PLACEHOLDER` | — | ? | ? | ? | ? | ? | protected (deployed detached) |
| `feature/reachy-sunday-sleep-to-9am-20261101` | `PLACEHOLDER` | — | ? | ? | ? | ? | #226 | protected |
| `feature/reachy-e2e-eleven-stage-20261104` | `PLACEHOLDER` | — | ? | ? | ? | ? | #236 | protected |
| `fix/reachy-conv-timeout-safe-20261101` | `PLACEHOLDER` | — | ? | ? | ? | ? | #225 | protected |

## Table 2 — Stashes (DO NOT pop/drop)

| Ref | SHA | Date | Subject | Note |
|-----|-----|------|---------|------|
| `stash@{0}` | `PLACEHOLDER` | ? | ? | shared; recover only after separately authorized |

## Table 3 — Worktree DAG

| Path | HEAD | Branch / detached | Locked / prunable | Parent | Purpose |
|------|------|-------------------|-------------------|--------|---------|
| `~/reachy-subconscious-expression-app` | `PLACEHOLDER` | `feat/lab-live-wire` | ? | canonical | canonical (deployed, protected) |
| `~/reachy-boot` | `PLACEHOLDER` | ? | ? | separate | boot |
| `reachy-wave-wt` | `PLACEHOLDER` | detached | ? | linked | deployed/protected |
| `reachy-f5-wt` | `PLACEHOLDER` | ? | ? | linked | linked |
| `reachy-issue11-wt` | `PLACEHOLDER` | ? | ? | linked | linked |

## Table 4 — Remote base and PR ownership

| Remote | Base branch | PR | Mergeable | Checks | Owner | Gate |
|--------|-------------|----|-----------|--------|-------|------|
| `origin` | `master` | #225 | ? | ? | owner | NO-GO until 3× physical 11/11 |
| `origin` | `master` | #226 | ? | ? | owner | needs controlled live acceptance |
| `origin` | `master` | #236 | ? | ? | owner | offline evidence only |
| `origin` | `master` | #233 | MERGED | — | owner | done |

## Table 5 — Change-set → issue → focused PR mapping

Rule: one coherent change set = one private issue = one isolated Ubuntu-Max PR.
Never develop in `teamstinky` or on the robot.

| Change set | Private issue | Focused PR (isolated branch/worktree) |
|------------|---------------|----------------------------------------|
| Conversation shutdown safety | #225 | PR #225 (NO-GO until physical 11/11) |
| Sunday quiet-hours end | #226 | PR #226 |
| 11-stage source-only e2e evidence | #236 / #234 | PR #236 |
| ROS 2 read-only adapter | #233 | PR #233 (MERGED) |
| Restricted artifact recovery | #239 | `offhost_preserve.py` (#272) |
| Archive verifier / release gate | #281 | `archive_verify.py` (#285/#286) |
| This register + read-only inventory | #227 | this doc + `scripts/git_inventory_readonly.py` |

## Table 6 — Inspection log (counts and paths only, never values)

Inspect untracked/modified files, screenshots, settings and binaries for
secrets, private interior imagery, licensing and size. **Never bulk-push.**

| Artifact | Category | Size | Secret / PII / license finding | Action |
|----------|----------|------|--------------------------------|--------|
| `PLACEHOLDER` | ? | ? | ? | ? |

## Table 7 — Preserved special-purpose folders

| Folder | Purpose | Preserved |
|--------|---------|-----------|
| `reachy-e2e/` | end-to-end evidence | yes — do not delete |
| `reachy-recovery-private/…` | recovery bundles | yes — on outage server |
| `app-git-all-refs.bundle`, `boot-git-all-refs.bundle` | all-refs backups | yes |
| `app-dirty-files.tar.gz`, `boot-dirty-files.tar.gz` | dirty-file backups | yes |

## Merge-readiness checklist (separate from CLEAN/MERGEABLE)

- [ ] Exact head SHA recorded and matches the reviewed commit.
- [ ] Security and privacy review complete (no secrets, tokens, private imagery).
- [ ] Offline tests pass; hardware acceptance recorded separately where required.
- [ ] Independent mandatory-gate attestations attached (not caller counts).
- [ ] Squash-merge readiness verified against the real remote.
- [ ] Separate explicit owner approval for any consequential merge/deploy.

## Recovered / removed worktrees log (fill only after separate authorization)

| Path | Action | Authorization | Date | Verified recoverable |
|------|--------|---------------|------|----------------------|
| `PLACEHOLDER` | ? | ? | ? | ? |

## Holds

No robot motor/audio/daemon changes, hard reset, stash pop/drop, force push,
bulk artifact upload, hardware access, paid inference, hosted CI, source release
or consequential merge without approval. Keep #225 and #226 protected. Keep #227
open until a read-only fresh inventory and safe reconciliation are recorded.