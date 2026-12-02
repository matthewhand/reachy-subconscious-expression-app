# Reachy private development — Ubuntu-Max outage handoff

**Snapshot:** 2026-11-05 AEDT. Private repository:
`matthewhand/reachy-subconscious-expression-app`.
This file is a source-only recovery index, not hardware acceptance or
authorization to delete protected worktrees.

## Verified Ubuntu-Max source inventory

The two Reachy app worktrees were clean (including untracked files) and
had **zero Git stashes**.

| Branch or local ref | Exact commit | Off-host GitHub status |
| --- | --- | --- |
| `feature/reachy-sunday-sleep-to-9am-20261101` | `94d2af68c1ff373eea8f77000607137f43a5fd1a` | Private PR #226 OPEN |
| `feature/reachy-e2e-eleven-stage-20261104` | `7fc79d8ad6a58b080537c52d937e9ad11bddf606` | Private PR #236 OPEN |
| `fix/reachy-conv-timeout-safe-20261101` | `64136a32d8473cf7b20199e1d5c9e508c4826c07` | Private PR #225 OPEN |
| `feature/reachy-ros2-readonly-20261103` | `1900ecb425b9261481cb285abe54943300fc2246` | Private PR #233 MERGED |
| Local `audit/reachy225-20261103` and 2 PR #225 recovery refs | `64136a32d8473cf7b20199e1d5c9e508c4826c07` | Same commit as private PR #225 |
| Local `recovery/20261103/ros2-readonly-pr233` | `1900ecb425b9261481cb285abe54943300fc2246` | Same commit as private PR #233 |
| Local `master` | `7efb4db1719bcbe45c4b52acce32bc88e1052d00` | Behind remote master; no unique unpushed tip |

Another historical app checkout, `reachy-sx-20261026`, was clean
at `a3e8f0eecfa6904138aefc32d4ec8afd6d341ba6`, reachable in
private remote master. Two other historically local source workspaces
were preserved into **separate private repositories** after privacy review:

- `matthewhand/pipecat-reachy-ming3-private` — all 19 Git commits,
  exact head `c701791a209d359b8ba068e953bbb0f3d9b62b26`;
  clean original checkout, 70 historic blobs screened for credential and
  personal media patterns.
- `matthewhand/pipecat-reachy-terse-source-private` — sanitized source
  snapshot, exact head `f84ea84984327a8bf91c4757ea175434f5df8404`;
  12 selected source/dependency files plus manifest. Original non-Git
  directory untouched. Environment files, logs and historical backups
  remain on-host, excluded from the private source snapshot.

Neither source archive is automatically merged or deployed into Reachy.
Restricted artifact recovery remains tracked in issue #239.

## Protected backup and robot limitations

Four nonempty files were checked on Ubuntu-Max in private
`reachy-recovery-private/20261103` storage:
`app-git-all-refs.bundle`, `boot-git-all-refs.bundle`,
`app-dirty-files.tar.gz` and `boot-dirty-files.tar.gz`.
They remain **on the outage server**, not independently verified on
off-host storage. They may contain private media, personas, model
weights, robot hardware evidence, or secrets. Do not bulk-push them
to GitHub or delete/overwrite them. Plan a separately authorised,
private, encrypted off-host backup and checksum validation.

The physical Reachy Mini was unreachable via the approved SSH route
(`No route to host`) during this check. Earlier evidence reported
dirty robot canonical and boot worktrees, protected linked worktrees,
one shared stash, and untracked private evidence. **None were modified,
committed, pushed or cleaned for this outage.** Keep private issue
#227 open until a read-only fresh inventory and safe reconciliation.

Continue in the [Git reconciliation register (#227)](GIT_RECONCILIATION_REGISTER_227.md);
refresh its placeholder SHAs with `scripts/git_inventory_readonly.py` on the
robot before any action.

## Open safety PRs and merge gates

- #225: conversation shutdown; requires three consecutive complete
  physical 11/11 silent passes and independent motor/sender recovery.
- #226: Sunday quiet-hours; requires safely controlled live acceptance.
- #236: 11-stage offline synthetic evidence contracts only; external
  attestation, watchdog and hardware verification are still missing.
- Historical PRs: individually review security, privacy, offline tests
  and acceptance before considering a squash merge.

A GitHub `CLEAN/MERGEABLE` result alone is **never** approval for these.
Do not merge or deploy safety-sensitive work during the outage.

## Safe source-only migration / restart

With authorised private GitHub access on a new machine:

    gh repo clone matthewhand/reachy-subconscious-expression-app
    cd reachy-subconscious-expression-app
    gh pr list --state open
    gh pr checkout 236

Keep each PR on a separate branch/worktree. Never force-clean the
physical robot's checkout, pop shared stash blindly, install a second
motor owner, run injection scripts or trigger audio/motion. Confirm
the actual runtime SHA and guardian state before any hardware work.

**Source-only cloud**: private repo, isolated tests/fixtures, no robot,
camera, audio, service restarts or unauthorised inference spending.
Physical acceptance cannot be proved by cloud CI.

**Hardware-capable laptop**: same private repo with a separately
approved, supervised Reachy SDK/guardian motor-owner bridge. Preserve
quiet hours, stop/recovery, single-owner locking and operator approval.
No automatic live E2E or deployment.

On return, check private GitHub heads, verify backup artifacts without
altering them, inventory all real robot worktrees/stashes read-only,
and continue issue #227. This documentation PR may be squash merged
without changing the open hardware P0 merge gates.
