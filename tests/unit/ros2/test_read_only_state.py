"""No ROS 2 installation, robot, network or hardware needed."""
from datetime import datetime, timedelta, timezone
from http.client import IncompleteRead
from io import BytesIO
from ipaddress import IPv4Address
import json
import math
import sys
import types
from urllib.error import URLError

import pytest

from reachy_subconscious_expression_app.ros2 import read_only_state as bridge


NOW = datetime(2026, 11, 3, 5, 0, 0, 250_000, tzinfo=timezone.utc)
# Synthetic origins. The fetch tests inject their own opener.
_PRIVATE_DAEMON_ORIGIN = f"http://{IPv4Address(bytes((10, 240, 0, 1)))}:8000"
_STOCK_MDNS_ORIGIN = "http://reachy-mini" + ".local:8000"


def payload(**overrides):
    data = {
        "timestamp": NOW.isoformat(),
        "head_joints": [0, .01, .02, .03, .04, .05, .06],
        "antennas_position": [-.2, .3],
    }
    data.update(overrides)
    return data


def test_joint_names_positions_and_source_timestamp():
    obs = bridge.parse_full_state(payload(), now=NOW)
    assert obs.names == (
        "body_rotation", "stewart_1", "stewart_2", "stewart_3",
        "stewart_4", "stewart_5", "stewart_6", "left_antenna", "right_antenna",
    )
    assert obs.positions == (0, .01, .02, .03, .04, .05, .06, -.2, .3)
    assert obs.stamp_sec == int(NOW.timestamp())
    assert obs.stamp_nanosec == 250_000_000


@pytest.mark.parametrize("field,value", [
    ("head_joints", None),
    ("head_joints", [0] * 6),
    ("head_joints", [0] * 8),
    ("head_joints", "wrong"),
    ("head_joints", [0] * 6 + [math.nan]),
    ("head_joints", [0] * 6 + [math.inf]),
    ("head_joints", [0] * 6 + [10 ** 400]),
    ("head_joints", [0] * 6 + [True]),
    ("head_joints", [0] * 6 + ["0"]),
    ("antennas_position", None),
    ("antennas_position", [0]),
    ("antennas_position", [0, 0, 0]),
    ("antennas_position", [0, math.inf]),
    ("antennas_position", [False, 0]),
])
def test_invalid_joint_values_fail_closed(field, value):
    with pytest.raises(ValueError):
        bridge.parse_full_state(payload(**{field: value}), now=NOW)


@pytest.mark.parametrize("stamp", [
    None, 123, "garbage", "2026-11-03T05:00:00",
    (NOW - timedelta(seconds=3)).isoformat(),
    (NOW + timedelta(seconds=1)).isoformat(),
])
def test_invalid_stale_future_timestamp_never_publishes(stamp):
    with pytest.raises(ValueError):
        bridge.parse_full_state(payload(timestamp=stamp), now=NOW)


def test_no_pretend_zero_telemetry_on_missing_data():
    with pytest.raises(ValueError):
        bridge.parse_full_state({"timestamp": NOW.isoformat()}, now=NOW)


def test_clock_freshness_boundary_and_timezone():
    stamp = NOW - timedelta(seconds=2)
    assert bridge.parse_full_state(payload(timestamp=stamp.isoformat()), now=NOW).positions
    with pytest.raises(ValueError):
        bridge.parse_full_state(payload(timestamp=stamp.isoformat()),
                                now=NOW + timedelta(microseconds=1))
    with pytest.raises(ValueError):
        bridge.parse_full_state(payload(), now=NOW.replace(tzinfo=None))
    with pytest.raises(ValueError):
        bridge.parse_full_state(payload(), now=NOW, max_age_s=float("nan"))


@pytest.mark.parametrize("url", [
    "http://8.8.8.8:8000", "https://example.com", "ftp://127.0.0.1",
    "http://127.0.0.1/admin", "http://127.0.0.1/?query=x",
    "http://user:pass@127.0.0.1:8000",
    "http://@127.0.0.1:8000", "http://:@127.0.0.1:8000",
    "http://:pass@127.0.0.1:8000", "http://user:@127.0.0.1:8000",
    "http://0.0.0.0:8000",
    "http://224.0.0.1", "http://169.254.1.1",
    "http://unexpected" + ".local:8000", "http://127.0.0.1:99999",
])
def test_daemon_origin_rejects_public_or_unexpected_addresses(url):
    with pytest.raises(ValueError):
        bridge.state_endpoint(url)


@pytest.mark.parametrize("url", [
    "http://localhost:8000", "http://127.0.0.1:8000",
    _PRIVATE_DAEMON_ORIGIN, _STOCK_MDNS_ORIGIN,
])
def test_daemon_origin_only_reads_opt_in_joint_fields(url):
    endpoint = bridge.state_endpoint(url)
    assert endpoint.startswith(url + "/api/state/full?")
    assert "with_head_joints=true" in endpoint
    assert "with_antenna_positions=true" in endpoint
    assert "with_head_pose=false" in endpoint


class FakeResponse:
    def __init__(self, content):
        self.content = BytesIO(content)

    def read(self, n=-1):
        return self.content.read(n)

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.content.close()


class FakeOpener:
    def __init__(self, content, error=None):
        self.content = content
        self.error = error
        self.calls = []

    def open(self, req, *, timeout):
        self.calls.append((req.full_url, timeout, req.get_header("Accept")))
        if self.error:
            raise self.error
        return FakeResponse(self.content)


def test_bounded_fake_response_no_real_network():
    op = FakeOpener(json.dumps(payload()).encode())
    result = bridge.fetch_full_state(_PRIVATE_DAEMON_ORIGIN, opener=op)
    assert result == payload()
    assert op.calls[0][1] == 1.0
    assert op.calls[0][2] == "application/json"


@pytest.mark.parametrize("content", [b"x" * 32_769, b"[]", b"{", b"null", b"[" * 2000 + b"]" * 2000])
def test_bounded_responses_fail_closed(content):
    with pytest.raises(ValueError):
        bridge.fetch_full_state("http://127.0.0.1:8000",
                                opener=FakeOpener(content))


def test_transport_failure_never_returns_synthetic_joints():
    with pytest.raises(URLError):
        bridge.fetch_full_state("http://127.0.0.1:8000",
                                opener=FakeOpener(b"", error=URLError("offline")))


def fake_ros(monkeypatch):
    published = []
    nodes = []

    class StubJointState:
        def __init__(self):
            self.header = types.SimpleNamespace(stamp=types.SimpleNamespace(sec=0, nanosec=0))
            self.name = []
            self.position = []

    class Node:
        def __init__(self, name, *, use_global_arguments, start_parameter_services):
            assert not use_global_arguments
            assert not start_parameter_services
            self.name = name
            self.timer = None
            self.warnings = []
            self.destroyed = False
            nodes.append(self)

        def create_publisher(self, msgtype, topic, size):
            assert msgtype is StubJointState
            assert topic == "/reachy_mini/joint_states"
            assert size == 10
            return types.SimpleNamespace(publish=published.append)

        def create_timer(self, period, callback):
            assert period == .5
            self.timer = callback

        def get_logger(self):
            return types.SimpleNamespace(warning=self.warnings.append)

        def destroy_node(self):
            self.destroyed = True

        def create_subscription(self, *args, **kwargs):
            raise AssertionError("Read-only node must never subscribe to controls")

        def create_service(self, *args, **kwargs):
            raise AssertionError("Read-only node must never expose motor services")

    mod = types.ModuleType("rclpy")
    mod.ok = lambda: False
    mod.init = lambda args=None: None
    mod.spin = lambda node: node.timer()
    mod.try_shutdown = lambda: None
    node_mod = types.ModuleType("rclpy.node")
    node_mod.Node = Node
    sensor = types.ModuleType("sensor_msgs")
    msg = types.ModuleType("sensor_msgs.msg")
    msg.JointState = StubJointState
    monkeypatch.setitem(sys.modules, "rclpy", mod)
    monkeypatch.setitem(sys.modules, "rclpy.node", node_mod)
    monkeypatch.setitem(sys.modules, "sensor_msgs", sensor)
    monkeypatch.setitem(sys.modules, "sensor_msgs.msg", msg)
    return published, nodes


def test_opt_in_ros_publisher_emits_only_valid_joints(monkeypatch):
    published, nodes = fake_ros(monkeypatch)
    monkeypatch.setattr(bridge, "fetch_full_state", lambda url: {
        **payload(), "timestamp": datetime.now(timezone.utc).isoformat(),
    })
    bridge.main(["--daemon-url", "http://127.0.0.1:8000"])
    assert len(published) == 1
    assert published[0].name == list(bridge.JOINT_NAMES)
    assert published[0].position == list(payload()["head_joints"] + payload()["antennas_position"])
    assert nodes[0].name == "reachy_mini_read_only_bridge"


def test_opt_in_ros_publisher_emits_nothing_on_network_failure(monkeypatch):
    published, _ = fake_ros(monkeypatch)
    def offline(url):
        raise URLError("offline")
    monkeypatch.setattr(bridge, "fetch_full_state", offline)
    bridge.main(["--daemon-url", "http://127.0.0.1:8000"])
    assert published == []


def test_empty_credential_authority_is_rejected_even_if_username_empty():
    from urllib.parse import urlsplit
    url = "http://@127.0.0.1:8000"
    assert urlsplit(url).username == ""  # Empty string is still not None.
    with pytest.raises(ValueError):
        bridge.state_endpoint(url)


def test_duplicate_and_out_of_order_samples_are_not_republished(monkeypatch):
    published, nodes = fake_ros(monkeypatch)
    stamp = datetime.now(timezone.utc) - timedelta(seconds=0.5)
    stamps = iter((stamp, stamp, stamp - timedelta(milliseconds=100),
                   stamp + timedelta(milliseconds=100)))
    monkeypatch.setattr(bridge, "fetch_full_state", lambda url: payload(
        timestamp=next(stamps).isoformat(),
    ))

    def spin(node):
        for _ in range(4):
            node.timer()

    monkeypatch.setattr(sys.modules["rclpy"], "spin", spin)
    bridge.main(["--daemon-url", "http://127.0.0.1:8000"])

    assert len(published) == 2
    assert len(nodes[0].warnings) == 1
    assert "stale" in nodes[0].warnings[0].lower()


def test_truncated_http_response_recovers_without_replaying_last_sample(monkeypatch):
    published, nodes = fake_ros(monkeypatch)
    stamp = datetime.now(timezone.utc) - timedelta(seconds=0.5)
    frames = iter((payload(timestamp=stamp.isoformat()), IncompleteRead(b"{"),
                   URLError("offline"), payload(timestamp=stamp.isoformat()),
                   payload(timestamp=(stamp + timedelta(milliseconds=100)).isoformat())))

    def fetch(url):
        frame = next(frames)
        if isinstance(frame, Exception):
            raise frame
        return frame

    def spin(node):
        for _ in range(5):
            node.timer()

    monkeypatch.setattr(bridge, "fetch_full_state", fetch)
    monkeypatch.setattr(sys.modules["rclpy"], "spin", spin)
    bridge.main(["--daemon-url", "http://127.0.0.1:8000"])

    assert len(published) == 2
    assert ["unavailable" in warning for warning in nodes[0].warnings] == [True, False]


def test_publisher_startup_failure_releases_ros_context(monkeypatch):
    _, nodes = fake_ros(monkeypatch)
    releases = []

    def fail_to_advertise(*args, **kwargs):
        raise RuntimeError("publisher startup failed")

    monkeypatch.setattr(sys.modules["rclpy.node"].Node, "create_publisher", fail_to_advertise)
    monkeypatch.setattr(sys.modules["rclpy"], "try_shutdown", lambda: releases.append(True))

    with pytest.raises(RuntimeError, match="publisher startup failed"):
        bridge.main(["--daemon-url", "http://127.0.0.1:8000"])

    assert nodes[0].destroyed
    assert releases == [True]


def test_partial_ros_initialization_failure_releases_context(monkeypatch):
    _, nodes = fake_ros(monkeypatch)
    releases = []

    def fail_to_init(args=None):
        raise RuntimeError("initialization failed after allocating a context")

    monkeypatch.setattr(sys.modules["rclpy"], "init", fail_to_init)
    monkeypatch.setattr(sys.modules["rclpy"], "try_shutdown", lambda: releases.append(True))

    with pytest.raises(RuntimeError, match="initialization failed"):
        bridge.main(["--daemon-url", "http://127.0.0.1:8000"])

    assert nodes == []
    assert releases == [True]


def test_already_initialized_ros_context_is_never_shutdown(monkeypatch):
    _, nodes = fake_ros(monkeypatch)
    releases = []
    monkeypatch.setattr(sys.modules["rclpy"], "ok", lambda: True)
    monkeypatch.setattr(sys.modules["rclpy"], "try_shutdown", lambda: releases.append(True))

    with pytest.raises(RuntimeError, match="separate ROS process"):
        bridge.main(["--daemon-url", "http://127.0.0.1:8000"])

    assert nodes == []
    assert releases == []
