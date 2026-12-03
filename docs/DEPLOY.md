# Deployment

Reachy supports two launch modes. **Standalone** runs the folded guardian and WebUI through systemd. **Daemon-managed** uses the installed `reachy_mini_apps` entry point and the connection supplied by the SDK. Both modes share the motor lock. Choose one owner before a transition.

## Verify a candidate off the robot

Use a private wheel and a disposable apps environment. Check its digest and load its entry point from outside the source checkout. See [the 0.0.3 package check and Auto setup](AUTO_VOICE.md), then run the [operator acceptance plan](UAT_PLAN.md) within its stated scope.

## Inspect the current installation

Identify the source revision or installed wheel used by the running process. A newer checkout does not refresh an older editable install’s entry-point metadata. Compare the daemon’s installed list and current app status with the standalone unit state and motor lock. The [daemon status guide](DAEMON_APP_STATUS.md) gives the read-only checks.

## Plan the approved transition

Before a live change, record the current package and configuration, the intended app and SDK versions, the single owner, and the verified rollback and shutdown path. Use the [daemon ownership and recovery procedure](DAEMON_APP_STATUS.md) for the maintenance window. Keep the optional boot unit inactive until approved installed acceptance confirms disabled motors and safe shutdown. The SDK’s ordinary Stop and Restart actions require their own hardware verification.

After an approved transition, verify the installed app is the intended owner, the WebUI reports the expected state, and a physical microphone-to-speaker conversation succeeds. A registered app can still fail the lifecycle or voice check.

## Runtime settings

Controls such as autosleep, quiet notifications and antenna noise-follow are managed separately from deployment. Reachy reads saved voice settings at the next conversation. Critical notifications persist until acknowledged, and an interrupted process can lose queued playback.
