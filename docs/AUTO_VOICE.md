# Reachy Auto voice

Auto uses the active voice pipeline on the configured Pipecat server. Reachy handles the wake word, microphone and playback. Pipecat chooses transcription, the language model and speech synthesis. The pipeline list displays the server’s choice.

## Set up Auto

1. Use a Reachy package with Auto support, starting with **0.0.3**. The apps environment needs the package’s `webrtc` extra or an existing compatible `aiortc` installation.
2. Confirm the configured `REACHY_PIPECAT_URL` points to your Pipecat listener. Enable the adapter with `REACHY_PIPECAT_ENABLED=1` and keep your intended [processing scope](PROCESSING_SCOPE.md). A LAN URL alone does not establish where its models run.
3. In **Settings → Audio & voice → Voice backend**, choose **Auto (Pipecat server)** and select **Save**. The saved setting takes precedence over old wake-word and realtime provider choices on the next conversation.
4. After an approved first conversation, return to **Audio & voice**. **Last detected Pipecat pipelines** shows the selected entry and the three model aliases. Older WebRTC runners without a catalog show **Using the default pipeline on an older Pipecat server.**

A listed pipeline describes server configuration. A successful spoken turn establishes whether the complete path works. Auto stops on an unusable path and keeps the configured processing scope.

![Reachy voice settings on a phone in dark mode, with Auto selected and the detected Pipecat pipeline shown](assets/auto-voice/auto-phone.png)

The installed UI shows a fixture catalog in these captures. See the [desktop settings](assets/auto-voice/auto-desktop.png) and the [desktop pipeline error](assets/auto-voice/error-desktop.png).

## Read voice status

Settings refreshes the status about every four seconds while the page is visible and Auto is selected.

| UI status | What to check |
| --- | --- |
| Reachy checks the server when a conversation starts | Start an approved conversation to populate the status. Saving Auto alone makes no voice call. |
| WebRTC adapter is missing | Check that `aiortc` is installed in the apps environment used by Reachy. |
| Pipecat is disabled, missing its server address, or blocked by processing scope | Check the adapter flag, server address and processing scope. |
| Pipecat did not return a usable pipeline catalog or WebRTC status | Check the configured runner’s `GET /status` and `GET /v1/voice/pipelines`. A catalog 404 is accepted only after a ready WebRTC status. |
| Pipecat could not start the voice session, or did not become ready | Check the server’s session startup logs. A healthy status response can coexist with a failed session. |
| WebRTC audio could not be established, or the connection was lost | Check WebRTC signaling and media reachability from Reachy. |
| Pipecat reported an error, or stopped after a pipeline error | Check the corresponding timestamp in Pipecat’s logs for the upstream cause. Reachy shows a fixed summary and keeps raw provider messages out of the UI. |

## Verified package

`reachy_subconscious_expression_app-0.0.3-py3-none-any.whl`

SHA-256 `183aeca51e057c48375604a023c5c8d46fe65bb42ecf6288a1e39c4363a722fa`

The wheel’s source is Reachy [`4ffb257b`](https://github.com/matthewhand/reachy-subconscious-expression-app/commit/4ffb257b4bb84242d9e68bb48a9636bbf03ff058), paired here with Pipecat [`63032d4b`](https://github.com/matthewhand/pipecat-lan-private/commit/63032d4b21629bf88d2fae37796fb3e2bbd781fc). The official SDK 1.8.4 checker installed, discovered and removed the wheel in an isolated off-robot environment. The x86 lifecycle harness used system PyGObject above the SDK’s declared range, so it does not establish ARM64 compatibility.

Before testing a local copy, compare its digest with the value above.

```sh
sha256sum reachy_subconscious_expression_app-0.0.3-py3-none-any.whl
```

For an offline install, use a local wheelhouse with the SDK and dependencies for the test platform. Set `WHEELHOUSE` to that directory and run this from the directory holding the app wheel.

```sh
python3 -m venv .venv-reachy-check
APP_WHEEL=./reachy_subconscious_expression_app-0.0.3-py3-none-any.whl
.venv-reachy-check/bin/python -m pip install --no-index --find-links "${WHEELHOUSE:?Set the local wheelhouse path}" \
  'reachy-mini==1.8.4' "${APP_WHEEL}[webrtc]"
.venv-reachy-check/bin/python -m pip check
```

Run this registration check with the same disposable interpreter.

```python
from importlib.metadata import distribution
from reachy_mini.apps.app import ReachyMiniApp

name = "reachy_subconscious_expression_app"
app = distribution(name)
(entry,) = app.entry_points.select(group="reachy_mini_apps", name=name)
assert issubclass(entry.load(), ReachyMiniApp)
print(app.version, entry.value)
```

The live robot’s existing 0.0.1 installation has no daemon app entry point. Switching from its standalone guardian to the official launcher requires the owner-approved [daemon ownership and recovery procedure](DAEMON_APP_STATUS.md).

## Check wake-word assets before testing on hardware

The 0.0.3 wheel contains no wake-word model files. Its fresh-install detector list is empty, and the listener exits when it has no loadable detectors. Run this inventory check with the intended apps interpreter. It reads package files without opening the microphone.

```python
from reachy_subconscious_expression_app.wakewords.registry import list_models

print(sorted(list_models()))
```

A wheel install that replaces an editable checkout can change where the registry looks for models. Track the approved packaging or provisioning path in [issue #296](https://github.com/matthewhand/reachy-subconscious-expression-app/issues/296).

## End-to-end evidence

The installed wheel completed three separate WebRTC sessions against the merged Pipecat runner in a network namespace with no external route.

| Synthetic run | Audio at Reachy | Diagnostic |
| --- | --- | --- |
| Initial conversation | Eight non-silent 48 kHz reply frames observed | Clear |
| Upstream synthesis returns HTTP 503 | Zero non-silent reply frames | `pipeline_error` |
| Reconnect after recovery | Eight non-silent 48 kHz reply frames observed | Cleared |

Each session closed the peer connection and microphone sender. All eight headless browser viewports passed Auto selection, Save and reload. Phone and desktop also displayed and cleared a fixture pipeline error without a page reload. Live installation, safe ownership handoff, wake-word provisioning, and a physical microphone-to-speaker turn remain open.
