# Deploy

How code in this repo reaches the live robot.

## Where the live robot reads from

The services import the installed package. For an editable install, the
active source comes from the installation checkout. Confirm the service
configuration, checkout path, branch and commit on the target before a
deployment. The commands below use the standard checkout path.

## 1. Land code on `master`

```bash
# in the worktree: commit the work
git -C <worktree> add -A && git commit -m "..."

# in the live checkout: squash-merge the branch (master must be clean first)
git -C /home/pollen/reachy-subconscious-expression-app merge --squash <branch>
git -C /home/pollen/reachy-subconscious-expression-app commit -m "..."
```

## 2. Restart to load new code — ORDER MATTERS

The `reachy-mini-daemon` owns the WebSocket / motor slot. Restarting the guardian
alone makes it crash-loop on the stale slot, so restart the daemon first:

```bash
sudo systemctl restart reachy-mini-daemon.service           # clears the slot
sleep 15
sudo systemctl restart reachy-subconscious-guardian.service # loads new code
# also restart reachy-subconscious-webui.service IF webui code changed
```

Production restarts require sign-off (live robot).

## 3. Verify

- New guardian pid in `/tmp/reachy-motor-heartbeat.json`.
- Lifecycle/guard in `/tmp/reachy-guardian-state.json`.

## No-restart changes

Persistent toggles are re-read live every tick — flip them via their HTTP
endpoints, no restart needed:

- `/autosleep`, `/audio/normalize`, `/notify/expression`,
  `/notify/quiet`, idle-mode config.
- `/antenna` controls the opt-in noise-follow animation. Expression writes
  use the separate antenna motion policy.

## Gotchas

- **Critical/high notifications persist and re-announce until ACK'd**, and
  survive restarts (the queue is persisted under `~/.local/state/reachy/`).
  Stale ones replay on the next boot — clear them with `POST /notify/ack {id}`.
- The desires/TTS queue (`/tmp/reachy-desires.jsonl`) is drained every tick and
  the in-memory play buffer is lost on restart — a long enqueued sequence is
  interrupted by a restart.
