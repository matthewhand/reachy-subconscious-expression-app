import math

from reachy_subconscious_expression_app.core.motor_nudge import (
    JOINTS,
    antennas_to_sdk,
    apply_absolute,
    apply_delta,
    clamp,
    operator_angles_from_joints,
    parse_arg,
    read_pose,
    snapshot_pose,
    zero_pose,
)


def test_parse_relative():
    assert parse_arg("head_yaw:+5.00") == ("head_yaw", 5.0)
    assert parse_arg("antenna_left:-2") == ("antenna_left", -2.0)
    assert parse_arg("nope:+5") is None
    assert parse_arg("head_yaw:999") is None
    assert parse_arg("") is None


def test_clamp_and_zero():
    assert clamp("body_yaw", 90) == 60.0
    assert clamp("head_pitch", -40) == -25.0
    z = zero_pose()
    assert set(z) == set(JOINTS)
    assert all(v == 0.0 for v in z.values())


def test_apply_absolute_and_delta(tmp_path):
    p = tmp_path / "pose.json"
    pose = apply_absolute("head_yaw", 12.4, path=p)
    assert pose["head_yaw"] == 12.4
    pose = apply_delta("head_yaw", 5, path=p)
    assert pose["head_yaw"] == 17.4
    pose = apply_absolute("head_yaw", 99, path=p)
    assert pose["head_yaw"] == JOINTS["head_yaw"]["max"]
    assert read_pose(p)["head_yaw"] == JOINTS["head_yaw"]["max"]


def test_operator_angles_from_joints():
    # SDK antennas = [right, left]; +raise right is negative on the right motor.
    jp = {
        "head": [math.radians(10.0), 0, 0, 0, 0, 0, 0],
        "antennas": [-math.radians(15.0), math.radians(20.0)],
        "head_pose": {"pos": [0, 0, 0], "quat": [0, 0, 0, 1]},
    }
    ang = operator_angles_from_joints(jp)
    assert ang["body_yaw"] == 10.0
    assert ang["antenna_left"] == 20.0
    assert ang["antenna_right"] == 15.0
    # Identity quat = world look 0; body at +10° → neck-relative yaw −10°.
    assert ang["head_yaw"] == -10.0
    assert abs(ang["head_pitch"]) < 0.01
    assert abs(ang["head_roll"]) < 0.01
    empty = operator_angles_from_joints(None)
    assert empty == zero_pose()


def test_world_look_yaw_follows_torso():
    from reachy_subconscious_expression_app.core.motor_nudge import world_look_yaw_deg
    pose = zero_pose()
    pose["body_yaw"] = 25.0
    pose["head_yaw"] = 5.0
    assert world_look_yaw_deg(pose) == 30.0
    # Turning Base yaw with neck-relative 0 must change world look by the same amount.
    pose["head_yaw"] = 0.0
    assert world_look_yaw_deg(pose) == 25.0


def test_antennas_to_sdk_roundtrip():
    pose = zero_pose()
    pose["antenna_left"] = 20.0
    pose["antenna_right"] = 15.0
    sdk = antennas_to_sdk(pose)
    jp = {"head": [0.0], "antennas": sdk, "head_pose": {"pos": [0, 0, 0], "quat": [0, 0, 0, 1]}}
    ang = operator_angles_from_joints(jp)
    assert ang["antenna_left"] == 20.0
    assert ang["antenna_right"] == 15.0


def test_delta_seeds_from_live_not_stale_file(tmp_path, monkeypatch):
    pose_file = tmp_path / "pose.json"
    joints_file = tmp_path / "joints.json"
    monkeypatch.setenv("REACHY_NUDGE_POSE_FILE", str(pose_file))
    monkeypatch.setenv("REACHY_JOINT_POSITIONS_FILE", str(joints_file))
    import reachy_subconscious_expression_app.core.motor_nudge as mn
    import reachy_subconscious_expression_app.subconscious.motor_state as ms
    monkeypatch.setattr(mn, "POSE_FILE", pose_file)
    monkeypatch.setattr(ms, "joints_file", lambda: joints_file)
    ms.write_joint_positions(
        [math.radians(18.0)] + [0.0] * 6,
        [-math.radians(10.0), math.radians(11.0)],
        head_pose={"pos": [0, 0, 0], "quat": [0, 0, 0, 1]},
        path=joints_file,
    )
    # Stale file says body is already at the stop — a +15 must start from live 18°.
    pose_file.write_text(
        '{"body_yaw": 60, "head_yaw": 0, "head_pitch": 0, "head_roll": 0,'
        ' "antenna_left": 0, "antenna_right": 0}',
        encoding="utf-8",
    )
    base = snapshot_pose(pose_file)
    assert abs(base["body_yaw"] - 18.0) < 0.05
    out = apply_delta("body_yaw", 15.0, path=pose_file, base=base)
    assert abs(out["body_yaw"] - 33.0) < 0.05


def test_antennas_only_goto_kwargs_omits_head_and_body():
    from reachy_subconscious_expression_app.core.motor_nudge import (
        antennas_only_goto_kwargs,
        is_antenna_joint,
        zero_pose,
    )
    assert is_antenna_joint("antenna_left")
    assert is_antenna_joint("antenna_right")
    assert not is_antenna_joint("head_yaw")
    pose = zero_pose()
    pose["antenna_left"] = 12.0
    pose["head_yaw"] = 9.0
    pose["body_yaw"] = 15.0
    kw = antennas_only_goto_kwargs(pose, duration=0.4)
    # Issue #54: body_yaw=None is explicit (SDK default 0.0 re-centres the
    # torso); still no head.
    assert set(kw.keys()) == {"antennas", "duration", "body_yaw"}
    assert kw["body_yaw"] is None
    assert "head" not in kw
    assert kw["duration"] == 0.4
    assert len(kw["antennas"]) == 2


def test_note_last_joint_roundtrip(tmp_path, monkeypatch):
    from reachy_subconscious_expression_app.core import motor_nudge as mn
    path = tmp_path / "last-joint.txt"
    monkeypatch.setattr(mn, "LAST_JOINT_FILE", path)
    mn.note_last_joint("antenna_right")
    assert mn.read_last_joint() == "antenna_right"
    mn.note_last_joint("head_pitch")
    assert mn.read_last_joint() == "head_pitch"
