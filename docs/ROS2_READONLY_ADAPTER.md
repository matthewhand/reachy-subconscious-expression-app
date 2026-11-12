# Read-only Reachy Mini ROS 2 JointState adapter

This decision covers the read-only ROS 2 source and its offline checks. Installation and hardware acceptance require a separate rollout.

## Architecture and ownership

The adapter consumes only the existing official Pollen daemon GET endpoint
/api/state/full with with_head_joints=true, with_antenna_positions=true,
and unrelated fields disabled. These fields and their ordering were verified
against the **installed 1.8.4** SDK on the robot, not merely newest upstream
documentation. It publishes sensor_msgs/msg/JointState on
/reachy_mini/joint_states, with the daemon HTTP *response* timestamp and radians.

The nine names are body_rotation, stewart_1 through stewart_6,
left_antenna and right_antenna. Head positions include the body rotation
first. The source reports joint positions, not commanded target poses or motor
torque. Its HTTP timestamp is generated when the daemon serves a request;
**it does not establish when the motors were last physically sampled**. It does not provide a TF tree: publishing
kinematic transforms requires matching the physical calibration and frame
conventions to the versioned URDF. The bridge names are telemetry channel
names. They are not an asserted mapping to URDF joints. See the pinned
[Pollen state router](https://github.com/pollen-robotics/reachy_mini/blob/v1.8.4/src/reachy_mini/daemon/app/routers/state.py),
[Pollen URDF route](https://github.com/pollen-robotics/reachy_mini/blob/v1.8.4/src/reachy_mini/daemon/app/routers/kinematics.py)
and [ROS 2 Humble JointState definition](https://github.com/ros2/common_interfaces/blob/humble/sensor_msgs/msg/JointState.msg).

**There are no control subscribers, actions, services, SDK handles, motor
operations or audio dependencies.** The existing Pollen daemon and subconscious
guardian remain the only authorized paths to robot motion; never start the
SocialMinds native ROS driver simultaneously.

## Optional runtime (not run during this milestone)

An authorized host already equipped with a compatible ROS 2 distribution,
rclpy and sensor_msgs may set `REACHY_DAEMON_URL` to the daemon origin and explicitly launch:

    python -m reachy_subconscious_expression_app.ros2.read_only_state \
      --daemon-url "$REACHY_DAEMON_URL" --period-s 0.5

No service files, autostart hooks, listeners, permission changes or ROS
installations are added to this app. Ubuntu-Max did not have rclpy at
source-audit time, so a real ROS 2 publisher has **not been tested**.

The bridge accepts only a private/loopback IP address, the explicit
stock Reachy Mini mDNS hostname or localhost as a daemon origin. Arbitrary public
hosts, embedded credentials, arbitrary paths and URL queries are rejected;
HTTP proxies and redirects are disabled for the state fetcher. It fetches
at most 32 KiB with a short bounded timeout. An unreachable daemon, malformed
JSON, invalid joint array, stale timestamp or future-dated sample produces
**no new ROS message**. The bridge logs an unavailable or stale status
when that condition begins. Duplicate and out-of-order source stamps are
suppressed, including after reconnect. A large backward source-clock
adjustment suspends publishing until source stamps catch up. Confirm the
clock correction before restarting the optional publisher.

ROS consumers must check the original header.stamp for freshness; the DDS
graph and the daemon LAN endpoint require separate network/security review.
This read-only prototype does **not** prove TLS, private DDS discovery, secure
cross-LAN bridging, calibration, or correct behaviour of every physical
joint when stationary/sleeping. Those are rollout gates, not implicit claims.

## Source-only verification

    python3 -m pytest -q tests/unit/ros2/test_read_only_state.py
    python3 -m compileall -q reachy_subconscious_expression_app/ros2
    git diff --check

Offline tests use synthetic daemon telemetry and mock rclpy; no robot,
microphone, camera, actuator, network fetch, ROS runtime, hosted CI or paid
inference is involved.

## Waveshare ownership boundary

The private rover source at revision 2fc44ded430274d382e5a1bcb25fb8d8679c2ea3
routes wheel commands through the app's motion dispatcher. Its
[control-mode handoff](https://github.com/matthewhand/ugv_rpi_private/blob/2fc44ded430274d382e5a1bcb25fb8d8679c2ea3/app.py#L582)
selects either Flask-owned direct UART or the ROS-owned UART. Its
[ROS motion path](https://github.com/matthewhand/ugv_rpi_private/blob/2fc44ded430274d382e5a1bcb25fb8d8679c2ea3/ros_motion.py#L381)
publishes Twist on /cmd_vel by default. The
[ESP32 bridge](https://github.com/matthewhand/ugv_rpi_private/blob/2fc44ded430274d382e5a1bcb25fb8d8679c2ea3/ros2/ugv_driver_min.py#L47)
consumes that topic for wheels and separately consumes /joint_states and
/ugv/joint_states for the camera pan/tilt joints. Keep the Reachy publisher
on /reachy_mini/joint_states and exclude remaps into rover command topics.

## Future motion action contract

Any future Reachy action server must send a bounded named pose request to
the guardian for arbitration through its existing motor owner. Admit only
authenticated operator principals over a restricted DDS enclave and bind
requests to an expiring, single-owner lease. A goal needs a unique request
ID, a deadline and an allowlisted pose ID. Reject replayed IDs, invalid or
out-of-range targets, conflicting owners, rate-limit violations and
expired leases. Resolve limits from the verified Reachy calibration and
clamp speed and duration inside the owner. The guardian must deny requests
during sleep, quiet, Guard, e-stop, stale state or loss of the watchdog.
Report queued, rejected, running and completed independently. Cancel on
lease loss, shutdown or e-stop. Wheels keep their separate rover gateway
and ownership policy.

The read-only publisher does not depend on the pending guardian shutdown
and sleep-schedule changes. Those gates apply before adding motion or
running acceptance on hardware.

## Rollout and rollback

On an authorized host with a compatible ROS runtime, verify the topic and
joint naming against the installed SDK in an isolated DDS domain. Compare
timestamps and observed joints to independent, read-only daemon telemetry.
Check loss of the daemon and stale timestamps before exposing the topic
to any consumers. Keep the Pollen daemon as the owner during this test.
Rollback stops the optional publisher and removes the consumer's topic
configuration. The Pollen daemon and rover controller require no restart.

ROS 2 remains an optional interoperability layer for the Pollen app.
