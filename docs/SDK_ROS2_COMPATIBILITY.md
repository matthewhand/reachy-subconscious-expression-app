# Reachy SDK and ROS 2 bootstrap compatibility

Development workstation source review on 13 November 2026. The off-robot SDK tests passed.
Keep the current Pollen daemon and guardian as the motor owners. Robot
installation and native ROS 2 cutover remain on hold until the backup,
capacity and hardware acceptance checks below pass.

## SDK wheel checks

| SDK wheel | Published SHA-256 | Offline checks |
| --- | --- | --- |
| 1.8.4 | 75e73b4c64110514df4a0457784fc4bb86e7a076fb11d55e4361da64afcd8ed9 | 118 passed |
| 1.14.0 | 7fc5fb12d209d59ee053590ac43f13ee712c9906793b00f733bef67f554f77b9 | 118 passed |

The wheel bytes matched PyPI and their PEP 740 attestations verified against
the Pollen GitHub publisher. The upstream release commits were
72477df3e5d52e404cfd0899fcd4d5235d9f56d5 for 1.8.4 and
c825877381a2f610e1acd6152b84fbf397655050 for 1.14.0.
See [Pollen 1.8.4](https://github.com/pollen-robotics/reachy_mini/releases/tag/v1.8.4),
[Pollen 1.14.0](https://github.com/pollen-robotics/reachy_mini/releases/tag/v1.14.0),
and [PyPI attestation verification](https://docs.pypi.org/attestations/consuming-attestations/).

The app wheel built from bf57188f5f40e581f57f53a377edbaa7d1b539bd advertises
its ReachyMiniApp through the reachy_mini_apps entry-point group. The
installed entry point loaded as a ReachyMiniApp subclass with each SDK
wheel. Tests covered guardian and daemon startup policy, motor lock,
app ownership, WebSocket setup, synthetic WebRTC teardown and JointState
parsing. The state query and joint fields used by the read-only bridge,
URDF route, application entry point and the used set_target/goto_target
parameters are present in both SDKs.

The test host was x86-64 with Python 3.12. Both runs used NumPy 2.5.4,
SciPy 1.18.1, aiohttp 3.14.5, websockets 15.0.1 and host PyGObject 3.48.2.
The 1.8.4 baseline passed with FastAPI 0.127.1 and Starlette 0.50.0,
within the wheel's Starlette range. The 1.14.0 run used FastAPI 0.139.0,
Starlette 1.3.1 and ONNX Runtime 1.27.0. These targeted import and test runs used the host's system
PyGObject, which exceeds both wheels' 3.46 upper bound. The runs do not
validate a supported dependency installation.

The actual ARM64 dependency solve, native GStreamer/ALSA/WebRTC media,
physical joint calibration and daemon LAN authentication still need
separate validation. SDK 1.14.0 adds a telemetry API and a pinned ONNX
Runtime dependency. PyPI publishes a CPython 3.13 Linux ARM64 wheel for
ONNX Runtime 1.27.0. Review telemetry settings, daemon network access and
the full ARM64 disk footprint before upgrade.

After staging the two PyPI wheels and their provenance JSON in a fresh
directory, verify each wheel with the PyPI tool:

    pypi-attestations verify pypi \
      --repository https://github.com/pollen-robotics/reachy_mini \
      --provenance-file "$provenance_json" "$sdk_wheel"

With the chosen wheel and its test dependencies installed in an isolated
Python environment, run from the tested app checkout:

    python -m pytest -q \
      tests/unit/app/test_daemon_app.py \
      tests/unit/app/test_folded_app.py \
      tests/unit/app/test_folded_ws_nocompress_212.py \
      tests/unit/guardian/test_sdk_ws_compression_211.py \
      tests/unit/guardian/test_daemon_idle_128.py \
      tests/unit/core/test_motor_lock.py \
      tests/unit/ros2/test_read_only_state.py \
      tests/unit/conversation/test_pipecat_transport.py

## Native ROS bootstrap and rollback

The [SocialMinds bootstrap 1.5.1 source](https://gitlab.iiia.csic.es/socialminds/robots/reachymini/reachy_mini_ros2_bootstrap/-/tree/1.5.1)
at ad877f1c80f827f704cb8e032cbb9879bea5a4d5 references image tag 1.10.0.
The registry manifest and config digests verified. The manifest digest is
sha256:541709179d033b9d8e3a47a2a8ccca9e7a715951416357c4479bfcdf155a8245
for Linux ARM64. Compressed layers total 870,779,682 bytes. Storage needs
also include unpacked layers, Docker and package overhead, and recovery
space. The historical free-space reading of roughly 1.2 GB is insufficient
evidence of capacity for that operation.

The native servo driver unit conflicts with the Pollen daemon. The
container uses host networking, privileged device access and the host
audio session. Bootstrap installation can restart audio services. Its
image helper checks the new manifest, then deletes prior matching images
and prunes dangling layers before the new pull succeeds. A failed pull
can leave neither version ready to start.

Before an approved cutover, inventory the running daemon/app mode,
installed versions, service state and current free space. Preserve the
OS image, service metadata, Python environment, previous image by digest
and configuration in a verified encrypted backup. Test recovery away from
the robot and measure the required free space on the target partition.
Keep Pollen running for a read-only ROS 2 facade. Native motion needs a
controlled, single-owner transition and separate acceptance.

For rollback from native ROS, stop and disable its driver before
restoring Pollen's daemon and the previous guardian launch mode. Restore
the saved audio and service configuration if bootstrap modified it.
Verify single ownership, device and audio readiness, and the expected
safe state before allowing any motion. Use the tested OS image if
package or service restoration fails.
