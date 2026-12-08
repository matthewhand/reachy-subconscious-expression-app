# Reachy Auto voice

Auto uses the active voice pipeline on the configured Pipecat server. Reachy handles the wake word, microphone and playback. Pipecat chooses transcription, the language model and speech synthesis. The pipeline list displays the server’s choice.

With the separate voice worker enabled by `REACHY_SEPARATE_VOICE=1`, this candidate pins Haru. That routing takes precedence over the saved Auto choice.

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

## Monitor the separate voice worker

The voice settings card reports the separate worker's live Haru and private
GPT-Live connection status alongside the saved backend choice. A Haru
failure remains visible through fallback. A new call reports the next Haru
connection attempt and its outcome. The card shows fixed diagnostics without
displaying provider messages.

The worker receives an explicit set of audio, safety and routing settings.
It receives the scoped bridge token when GPT-Live fallback is enabled.
The speaker requires a fresh Guardian heartbeat and checks the E-stop,
sleep lock and Guard state during playback.

During a separate-worker call, the local Stop detector stays available while
wake detection is paused. An accepted Stop cancels that worker call through
the normal call-end path. Explicit Guardian hang-up cleanup and real detector
acceptance remain release gates.

## Build and verify a voice wheel

Use approved local copies of the wake models and a disposable build directory.
The default `okay_nabu` and `stop` detectors each need a manifest and matching
TensorFlow Lite weights. The staging script checks the pairs before writing
and leaves existing model directories in place.

~~~sh
REV=$(git rev-parse HEAD)
BUILD=$(mktemp -d)
mkdir "$BUILD/source"
git archive "$REV" | tar -x -C "$BUILD/source"
python3 "$BUILD/source/scripts/fetch_wakeword_models.py" --release \
  --src "${REACHY_WAKEWORD_MODELS_SRC:?Set the approved model directory}"
SOURCE_DATE_EPOCH=$(git show -s --format=%ct "$REV") \
  python3 -m pip wheel --no-deps --no-build-isolation --no-index \
  --wheel-dir "$BUILD/wheels" "$BUILD/source"
~~~

In a fresh apps test environment, use the approved local wheelhouse for the
target SDK, the `pymicro-wakeword` runtime, and the app dependencies. Include
the `webrtc` extra for Pipecat Auto. Set `APP_WHEEL` to the absolute path
of the generated wheel. Run the following outside the source tree with the
test environment's Python.

~~~sh
python -m pip install --no-index --find-links "${WHEELHOUSE:?Set the offline wheelhouse}" \
  "reachy-mini==${REACHY_SDK_VERSION:?Set the target SDK version}" \
  "pymicro-wakeword==${REACHY_DETECTOR_VERSION:?Set the target detector version}" \
  "${APP_WHEEL}[webrtc]"
python -m pip check
python -I "$BUILD/source/scripts/verify_voice_wheel.py" "$APP_WHEEL"
~~~

The verifier compares installed package files with the wheel, imports its
daemon entry point, and loads both detectors without opening a microphone.
Optional detector pairs must also come from the approved source. Test any
optional detector you intend to offer separately.
Record its JSON receipt with the Git revision and target architecture. Keep
existing robot models available for rollback. Live ownership and recovery
use the [daemon procedure](DAEMON_APP_STATUS.md).

## Verified package

The following receipt applies to the December 3 artifact.

`reachy_subconscious_expression_app-0.0.3-py3-none-any.whl`

SHA-256 `183aeca51e057c48375604a023c5c8d46fe65bb42ecf6288a1e39c4363a722fa`

The wheel’s source is Reachy [`4ffb257b`](https://github.com/matthewhand/reachy-subconscious-expression-app/commit/4ffb257b4bb84242d9e68bb48a9636bbf03ff058), paired here with Pipecat [`63032d4b`](https://github.com/matthewhand/pipecat-lan-private/commit/63032d4b21629bf88d2fae37796fb3e2bbd781fc). The official SDK 1.8.4 checker installed, discovered and removed the wheel in an isolated off-robot environment. The x86 lifecycle harness used system PyGObject above the SDK’s declared range, so it does not establish ARM64 compatibility.

The earlier wheel lacks wake models. [Local model provisioning #344](https://github.com/matthewhand/reachy-subconscious-expression-app/pull/344) was added afterward.

## End-to-end evidence

On December 3, the installed wheel completed three separate WebRTC sessions against the paired Pipecat runner in a network namespace with no external route.

| Synthetic run | Audio at Reachy | Diagnostic |
| --- | --- | --- |
| Initial conversation | Eight non-silent 48 kHz reply frames observed | Clear |
| Upstream synthesis returns HTTP 503 | Zero non-silent reply frames | `pipeline_error` |
| Reconnect after recovery | Eight non-silent 48 kHz reply frames observed | Cleared |

Each session closed the peer connection and microphone sender. All eight headless browser viewports passed Auto selection, Save and reload. Phone and desktop also displayed and cleared a fixture pipeline error without a page reload. Live installation, safe ownership handoff, wake-word provisioning, and a physical microphone-to-speaker turn remain open.
