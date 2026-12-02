# Outage preservation runbook — issue #239

**Scope:** the four private recovery archives on Ubuntu-Max only
(`app-git-all-refs.bundle`, `boot-git-all-refs.bundle`,
`app-dirty-files.tar.gz`, `boot-dirty-files.tar.gz`) and the original non-Git
Pipecat terse directory. The robot is unreachable; this runbook is the
offline-safe procedure the owner executes when the archives are reachable.

**Never** upload restricted archives, audio, images, weights or credentials to a
source repository. **Never** delete or overwrite the on-host originals until a
restore is proven.

## Step 0 — classify first (offline)

Before touching any destination, classify the candidate set so nothing
restricted is ever copied into a source repo:

~~~bash
python3 -m reachy_subconscious_expression_app.scripts.restricted_scan \
    --manifest /path/to/manifest.json    # or: --scan /path/to/dir
~~~

Exit 1 means restricted artifacts are present — stop and keep them off-host.
See [restricted artifact classification](RESTRICTED_ARTIFACT_CLASSIFICATION_239.md).

## Step 1 — choose an approved encrypted destination

Owner decision. The destination MUST be:

- encrypted at rest (e.g. an encrypted volume or age/gpg-encrypted store),
- private and off-host (not a source repository, not a shared drive),
- under defined key custody (the owner holds the recovery key),
- large enough for the four archives with headroom.

Record the destination label (not credentials) in the preservation report.

## Step 2 — verify checksums (read-only)

Compute and record SHA-256 for each archive, then verify with the source
verifier. `--execute` is unsupported and always exits 2; this tool only reads.

~~~bash
python3 -m reachy_subconscious_expression_app.scripts.offhost_preserve \
    --manifest /path/to/manifest.json \
    --dest "<approved encrypted destination label>" \
    --report /path/on/robot/report.json
~~~

The manifest is a JSON object with a non-empty `archives` list; each entry needs
an absolute `path`, a `name`, and a 64-hex `expected_sha256`. The tool refuses
symlinked sources, duplicate names, relative paths and malformed checksums.

For container safety (path traversal, escaping links, copy-claim members,
overwrite, truncation) run the read-only archive verifier with `--go`:

~~~bash
python3 scripts/archive_verify.py /path/to/app-dirty-files.tar.gz --go
python3 scripts/archive_verify.py /path/to/app-git-all-refs.bundle --go
~~~

Any FAIL means do not proceed.

## Step 3 — copy to the destination (owner, out of band)

Only after Steps 0–2 pass, copy the archives to the approved encrypted
destination using the owner's normal encrypted-transfer tooling. This repository
does not copy. Recompute SHA-256 at the destination and compare to Step 2.

## Step 4 — restore into isolation and re-verify

Restore into a fresh, isolated directory (never in place). Re-run
`archive_verify.py --go` and `offhost_preserve` against the restored copies.
Confirm the restored tree matches expectations before any use.

## Step 5 — preserve originals

Keep the on-host originals read-only and intact until the restore is proven.
Do not delete, move or overwrite them. Robot worktrees and the shared stash
remain tracked in #227.

## STOP — robot/owner-gated

Accessing the four archives, computing their real checksums, choosing and
provisioning the destination, the actual copy/restore, and any cleanup are
owner/robot-gated. This runbook makes that execution deterministic and safe; it
does not perform it. Keep #239 open until the owner records the verified
destination, checksums and restore evidence.