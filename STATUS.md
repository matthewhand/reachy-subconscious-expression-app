# STATUS

## Release evidence

The hardware-free demo and the December 3 Auto voice results cover earlier
artifacts. The current candidate needs an installed verification record tied to
the Reachy and Pipecat revisions, wheel SHA-256, SDK, detector runtime and
target architecture. See [CHANGELOG.md](CHANGELOG.md) for recent merged changes
and [readiness rubric #258](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/258).

| Gate | Evidence required for this candidate |
| --- | --- |
| Fresh install and upgrade | Build from a tracked source archive with approved wake models. Load the daemon entry point, default wake detector and Stop detector from the installed wheel. Preserve existing configuration and models. [Package procedure](docs/AUTO_VOICE.md#build-and-verify-a-voice-wheel) |
| Voice and diagnostics | Exercise session startup, one synthetic turn, a transcript entry, a provider fault and recovery. In the same installed flow, verify the normal Settings UI shows and clears a safe diagnostic. Check all eight viewports. [Conversation acceptance #299](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/299) |
| Process ownership and rollback | Verify one Guardian motor owner and one audio owner, including worker startup failure and shutdown. Validate the configured primary and fallback using fixture responses. [Voice split #476](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/476) · [Daemon procedure](docs/DAEMON_APP_STATUS.md) |
| Physical acceptance | Confirm daemon discovery, safe shutdown and rollback on the target. Record three consecutive complete 11-stage hardware runs under supervision. [Hardware acceptance #234](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/234) |
| Publication | Complete the private-source, asset licensing and screenshot privacy review and record the exact approved release. [Open issues](https://github.com/matthewhand/reachy-subconscious-expression-app/issues) · [Open pull requests](https://github.com/matthewhand/reachy-subconscious-expression-app/pulls) |

## Deployment reference

| Service | Role |
|---------|------|
| `reachy-subconscious-guardian` | Folded app: motors, conv, wake, lifecycle |
| `reachy-subconscious-webui` | Sidecar dashboard `:8082` |

See [the deployment guide](docs/DEPLOY.md) for locating the checkout and
confirming the running revision before deployment.

## Operator WebUI (truthful IA)

| Surface | Reality |
|---------|---------|
| Home | `/glance` — Simple defaults to **kiosk** (`data-stage=kiosk` without `?stage=`); Split Companion & Workbench available via [split UI parity](docs/WEBUI_SPLIT_PARITY.md) |
| Spectrum | One header chip flips Simple ↔ Full in place (`reachy-ui-density`). Settings is the gear; Diary, notifications, and E-STOP remain visible at either density. |
| Hero | Camera poster on Simple kiosk (fresh `/camera/latest.jpg` when available) plus 3D pose HUD and RMS/class-band Spectra + Volume strip. |
| Sleep | Sleep↔Active on the mode strip. Exiting Sleep stands Mini upright, looking ahead. |
| Glance mode pad | Sleep, Statue, Animated, Chat and Guard. Open Puppet tools from overlay controls. |
| Hang up | Active only while `conscious.alive` / session / speaking — not mere LISTENING. |
| E-STOP | Always visible. Red reserved for `killMotors`. |
| Overview tab | **Retired** — strip in chrome only. |
| Settings hub | `/settings` titled **Settings — Core**. |
| Topbar thumb | Optional latest saved Guard capture. Live WebUI frames require active Guard. |
| Vision LLM | **OFF** by default; `look_at` uses YOLO-World weights on disk if present. |

## In progress / not claimed done

| Item | Status |
|------|--------|
| Voice Phase 3 (chat/announce parity) | **WIP banner stays** — see #312 |
| Conversation actually speaking | Live `session.update` + `/transcript` verification tracked in #299 |
| Vision LLM deep-pass | **OFF** — look-at does not require it |
| `wake_word_armed` while LISTENING | **By design** — wake-word is Sleep-only |
| `/guard/latest_capture` | Gallery; can be hours stale. Not “now” |
| Wake-word assets on a fresh install | The 0.0.3 wheel excludes large model binaries; #344 added local provisioning and packaging checks. |

## Operator references

- [Architecture overview](docs/ARCHITECTURE.md)
- [Operator acceptance](docs/UAT_PLAN.md)
- [Operational modes](docs/OPERATIONAL_MODES.md) and [lifecycle](docs/STATE_MACHINE.md)
- [Current viewport behaviour](docs/VIEWPORTS.md)
- [Historical WebUI design notes](docs/WEBUI_MAKEOVER.md)
