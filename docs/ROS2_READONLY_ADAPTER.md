# Read-only Reachy Mini ROS 2 JointState adapter

Status: source-only prototype for private issue #228. **Not installed, launched, deployed or hardware-validated.**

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
kinematic transforms requires verified robot description/URDF, joint
calibration and frame convention review.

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
**no new ROS message**, never a zero-valued synthetic reading.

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

## Follow-on milestones before any motor command

1. Verify full Pollen daemon joint-state semantics and sleep behavior on a
   separately approved read-only acceptance session, with guardian motor
   ownership contract and safe local e-stop state.
2. Use an authenticated command broker routed through a guardian allowlist,
   never direct head/Stewart actuator commands or an arbitrary ROS executor.
3. Require operator lease, accurate status/ack, bounded pose constraints,
   velocity/rate limits, duplicate/replay rejection, loss-of-link watchdog,
   e-stop and sleep/quiet/guard conflict checks.
4. Only then consider Waveshare UGV base /cmd_vel forwarding through its
   independently verified shared wheel-motor gateway. Do not mix that base
   controller with Reachy's head motor owner.

ROS 2 is not a requirement for the Pollen app marketplace; this bridge is
an independent interoperability layer and does not turn our app into a
ROS 2-native replacement for the official daemon.
