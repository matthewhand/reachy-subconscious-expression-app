"""Read-only ROS 2 JointState publisher backed by Pollen's daemon.

This module opens *no* robot SDK handle and contains no ROS subscriptions,
services or motor command paths. Importing it has no network side effects.
The ROS runtime is optional; core parsing has no ROS dependency.
"""
from __future__ import annotations

import argparse
import ipaddress
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import (
    HTTPRedirectHandler, ProxyHandler, Request, build_opener,
)

# Grounded in installed Pollen Reachy Mini 1.8.4:
# /api/state/full?with_head_joints=true yields body rotation + six Stewart
# actuators; antennas_position yields (left, right). All in radians.
JOINT_NAMES = (
    "body_rotation",
    "stewart_1", "stewart_2", "stewart_3",
    "stewart_4", "stewart_5", "stewart_6",
    "left_antenna", "right_antenna",
)
_MAX_RESPONSE_BYTES = 32_768


@dataclass(frozen=True)
class JointObservation:
    """Validated, timestamped values for sensor_msgs/JointState."""

    names: tuple[str, ...]
    positions: tuple[float, ...]
    stamp_sec: int
    stamp_nanosec: int


def _joint_tuple(value: object, *, field: str, size: int) -> tuple[float, ...]:
    if not isinstance(value, (list, tuple)) or len(value) != size:
        raise ValueError(f"{field} must contain {size} joint positions")
    if any(isinstance(v, bool) or not isinstance(v, (float, int))
           for v in value):
        raise ValueError(f"{field} contains a non-numeric joint position")
    numbers = tuple(float(v) for v in value)
    if any(not math.isfinite(v) for v in numbers):
        raise ValueError(f"{field} contains a non-finite joint position")
    return numbers


def parse_full_state(
    payload: Mapping[str, Any],
    *,
    now: datetime | None = None,
    max_age_s: float = 2.0,
) -> JointObservation:
    """Reject incomplete, stale or future-dated daemon telemetry.

    No fake zero angles are emitted on failure. Consumers must additionally
    check the source timestamp because a ROS publisher can go offline.
    """
    if not isinstance(payload, Mapping):
        raise ValueError("state payload must be an object")
    raw_time = payload.get("timestamp")
    if not isinstance(raw_time, str):
        raise ValueError("state timestamp must be an ISO-8601 string")
    try:
        stamp = datetime.fromisoformat(raw_time.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("invalid state timestamp") from exc
    if stamp.tzinfo is None or stamp.utcoffset() is None:
        raise ValueError("state timestamp must include a timezone")
    current = now if now is not None else datetime.now(timezone.utc)
    if current.tzinfo is None or current.utcoffset() is None:
        raise ValueError("comparison clock must include a timezone")
    if isinstance(max_age_s, bool) or not isinstance(max_age_s, (int, float)):
        raise ValueError("invalid telemetry freshness limit")
    if not math.isfinite(max_age_s) or max_age_s <= 0 or max_age_s > 60:
        raise ValueError("telemetry freshness limit out of range")
    age = (current - stamp).total_seconds()
    if age > max_age_s or age < -0.5:
        raise ValueError("state telemetry stale or unexpectedly future-dated")

    head = _joint_tuple(payload.get("head_joints"), field="head_joints", size=7)
    antennas = _joint_tuple(
        payload.get("antennas_position"), field="antennas_position", size=2,
    )
    utc = stamp.astimezone(timezone.utc)
    seconds = int(utc.timestamp())
    return JointObservation(
        JOINT_NAMES, head + antennas, seconds, utc.microsecond * 1_000,
    )


def state_endpoint(daemon_url: str) -> str:
    """Only explicit private daemon origins; no credentials, redirects or proxy."""
    parts = urlsplit(daemon_url)
    if (parts.scheme not in ("http", "https") or not parts.netloc
            or parts.username is not None or parts.password is not None
            or parts.path not in ("", "/") or parts.query or parts.fragment):
        raise ValueError("expected a private daemon HTTP(S) origin, no credentials")
    hostname = parts.hostname or ""
    if hostname not in ("localhost", "reachy-mini.local"):
        try:
            address = ipaddress.ip_address(hostname)
        except ValueError as exc:
            raise ValueError("daemon hostname is not an approved local origin") from exc
        if (address.is_multicast or address.is_unspecified
                or address.is_link_local or address.is_reserved
                or not (address.is_private or address.is_loopback)):
            raise ValueError("daemon IP address is not private/loopback")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError("invalid daemon port") from exc
    if port is not None and not 1 <= port <= 65535:
        raise ValueError("invalid daemon port")
    query = urlencode({
        "with_control_mode": "false",
        "with_head_pose": "false",
        "with_head_joints": "true",
        "with_body_yaw": "false",
        "with_antenna_positions": "true",
    })
    return urlunsplit((parts.scheme, parts.netloc, "/api/state/full", query, ""))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None  # Never forward a request or its headers to another host.


def fetch_full_state(
    daemon_url: str, *, timeout_s: float = 1.0, opener: Any = None,
) -> Mapping[str, Any]:
    """One bounded GET. No robot SDK import, proxy, redirect or control request."""
    endpoint = state_endpoint(daemon_url)
    if not isinstance(timeout_s, (float, int)) or isinstance(timeout_s, bool):
        raise ValueError("invalid timeout")
    if not 0 < timeout_s <= 5:
        raise ValueError("timeout must be within (0, 5] seconds")
    client = opener if opener is not None else build_opener(ProxyHandler({}), _NoRedirect())
    with client.open(Request(endpoint, headers={"Accept": "application/json"}),
                     timeout=timeout_s) as response:
        raw = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(raw) > _MAX_RESPONSE_BYTES:
        raise ValueError("daemon response exceeds the read-only size limit")
    value = json.loads(raw)
    if not isinstance(value, dict):
        raise ValueError("daemon response must be a JSON object")
    return value


def main(argv: list[str] | None = None) -> None:
    """Explicit ROS 2 entrypoint; no running service is installed."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--daemon-url", required=True,
                        help="Private Pollen daemon origin, e.g. http://reachy-mini.local:8000")
    parser.add_argument("--period-s", type=float, default=0.5)
    args = parser.parse_args(argv)
    state_endpoint(args.daemon_url)
    if not math.isfinite(args.period_s) or not 0.2 <= args.period_s <= 10:
        parser.error("--period-s must be between 0.2 and 10 seconds")

    try:
        import rclpy
        from rclpy.node import Node
        from sensor_msgs.msg import JointState
    except ImportError as exc:
        parser.error(f"ROS 2 rclpy / sensor_msgs unavailable: {exc}")

    rclpy.init(args=None)
    node = Node("reachy_mini_read_only_bridge")
    publisher = node.create_publisher(JointState, "/reachy_mini/joint_states", 10)

    def publish_once() -> None:
        try:
            sample = parse_full_state(fetch_full_state(args.daemon_url))
        except (ValueError, OSError, HTTPError, json.JSONDecodeError) as exc:
            # Fail closed: no zero-valued 'current' positions on lost telemetry.
            node.get_logger().warning("Read-only Reachy telemetry unavailable: %s" %
                                      type(exc).__name__)
            return
        msg = JointState()
        msg.header.stamp.sec = sample.stamp_sec
        msg.header.stamp.nanosec = sample.stamp_nanosec
        msg.name = list(sample.names)
        msg.position = list(sample.positions)
        publisher.publish(msg)

    node.create_timer(args.period_s, publish_once)
    try:
        rclpy.spin(node)
    finally:
        node.destroy_node()
        rclpy.shutdown()


if __name__ == "__main__":
    main()
