# Reachy daemon app and Home Assistant status

Home Assistant's Reachy integration, a saved dashboard card, the daemon's
installed app list, and the currently running app are separate checks. In
standalone mode the guardian may be healthy while the daemon reports no
managed app running.

## Read-only diagnosis

1. In Home Assistant, open **Settings → Devices & services → Reachy Mini**.
   Check the entity registry and the saved dashboard view. The last verified
   saved configuration was **AI Workbench → Best Combinations**, with the
   **Reachy Mini (2848)** Entities card. Check the authenticated dashboard
   render separately and preserve the other cards.
2. On the daemon host, query the official REST API with GET requests only.
   Compare /api/apps/list-available, /api/apps/current-app-status and
   /api/daemon/robot-app-lock-status for your installed SDK version. The
   expected app ID is reachy_subconscious_expression_app. An empty
   current-app status is expected when the standalone guardian is active.
3. In the daemon's apps Python environment, inspect installed package
   metadata for the reachy_mini_apps entry point. The expected value is
   reachy_subconscious_expression_app.main:ReachySubconsciousExpressionApp.
   Checking a source checkout's pyproject.toml alone cannot establish
   registration in that environment.
4. Check the standalone guardian and WebUI unit states and the shared motor
   lock. For a managed launch, the daemon must report this app as its sole
   local holder. The app must acquire the same file lock used by the
   standalone guardian before the SDK context, mixer setup or WebUI starts.

## Acceptance and rollback

The startup guard has offline tests with the published SDK wheels. On-device
acceptance still requires the actual package environment, daemon registration,
HA dashboard render and a separately approved single-owner transition. Keep
the existing guardian in service until the controlled transition is approved.

For an approved rollback, stop the daemon-managed app first and verify its
slot and shared lock are free. Restore the previously verified standalone
guardian and WebUI units, then verify one owner and a safe resting state.
The HA integration and dashboard can be inspected independently of the
ownership transition.
