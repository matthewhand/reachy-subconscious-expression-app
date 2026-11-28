"""The protocol layer is the single write path to the chassis. Safety lives here."""

from __future__ import annotations

import json
import math

import pytest

from reachy_subconscious_expression_app.rover import protocol as P


def _decode(b: bytes) -> dict:
    assert b.endswith(b"\n") and b.count(b"\n") == 1
    return json.loads(b)


def test_allowed_reads_encode_to_compact_json_lines():
    assert _decode(P.encode({"T": 130})) == {"T": 130}
    assert _decode(P.encode({"T": 126})) == {"T": 126}
    assert P.encode({"T": 130}) == b'{"T":130}\n'


def test_extra_keys_on_read_commands_are_dropped():
    assert _decode(P.encode({"T": 130, "cmd": 0, "junk": 1})) == {"T": 130}


def test_speed_command_is_hard_clamped():
    out = _decode(P.encode({"T": 1, "L": 5.0, "R": -9.0}))
    assert out == {"T": 1, "L": P.MAX_SPEED_MPS, "R": -P.MAX_SPEED_MPS}
    assert P.MAX_SPEED_MPS <= 0.10


def test_speed_command_sends_floats_even_for_int_input():
    assert P.encode({"T": 1, "L": 0, "R": 0}) == b'{"T":1,"L":0.0,"R":0.0}\n'


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf, "fast", None, [1], True])
def test_speed_command_rejects_non_finite_or_non_numeric(bad):
    with pytest.raises(P.ForbiddenCommand):
        P.encode({"T": 1, "L": bad, "R": 0.0})
    with pytest.raises(P.ForbiddenCommand):
        P.encode({"T": 1, "L": 0.0, "R": bad})


def test_speed_command_needs_both_wheels():
    with pytest.raises(P.ForbiddenCommand):
        P.encode({"T": 1, "L": 0.05})


def test_pwm_command_only_allowed_as_zero():
    assert _decode(P.encode({"T": 11, "L": 0, "R": 0})) == {"T": 11, "L": 0, "R": 0}
    for cmd in ({"T": 11, "L": 1, "R": 0}, {"T": 11, "L": 0, "R": -60}, {"T": 11, "L": 255, "R": 255}):
        with pytest.raises(P.ForbiddenCommand):
            P.encode(cmd)


def test_wifi_off_persisting_command_is_blocked():
    """T:401 cmd:0 persists WiFi off across reboots. Never, under any argument."""
    for cmd in ({"T": 401, "cmd": 0}, {"T": 401, "cmd": 1}, {"T": 401}, {"T": "401", "cmd": 0}, {"T": 401.0, "cmd": 0}):
        with pytest.raises(P.ForbiddenCommand):
            P.encode(cmd)
    assert 401 in P.FORBIDDEN_TX
    assert 401 not in P.ALLOWED_TX


@pytest.mark.parametrize("code", [402, 403, 404, 405, 406, 407, 408, 600, 601, 602, 603, 604, 900,
                                  136, 129, 127, 2, 4, 131, 142, 143, 133, 134, 135, 138, 140, 13,
                                  200, 210, 242, 300, 306, 501, 502, 503])
def test_persisting_radio_reboot_and_config_codes_are_blocked(code):
    with pytest.raises(P.ForbiddenCommand):
        P.encode({"T": code, "cmd": 0})


def test_every_code_outside_the_allowlist_is_refused():
    """Sweep: only 1, 11, 126 and 130 can ever be encoded."""
    encodable = set()
    for code in range(-5, 1600):
        try:
            P.encode({"T": code, "L": 0, "R": 0})
            encodable.add(code)
        except P.ForbiddenCommand:
            pass
    assert encodable == {1, 11, 126, 130}
    assert P.ALLOWED_TX == frozenset({1, 11, 126, 130})


@pytest.mark.parametrize("bad", [None, [], "T", {"x": 1}, {"T": None}, {"T": "abc"}, {"T": True}])
def test_malformed_commands_are_refused(bad):
    with pytest.raises(P.ForbiddenCommand):
        P.encode(bad)


def test_decode_line_ignores_noise_and_partials():
    assert P.decode_line(b'{"T":1001,"v":11.8}\n') == {"T": 1001, "v": 11.8}
    assert P.decode_line(b"hello\n") is None
    assert P.decode_line(b'{"T":1001,"v":') is None
    assert P.decode_line(b'{"x":1}') is None
    assert P.decode_line(b"") is None


def test_boot_banner_detection():
    assert P.is_boot_banner(b"ets Jul 29 2019 12:21:46\n")
    assert P.is_boot_banner(b"rst:0x1 (POWERON_RESET),boot:0x13\n")
    assert not P.is_boot_banner(b'{"T":1001}\n')


def test_duration_cap_is_one_second():
    assert P.MAX_DURATION_S <= 1.0
    assert P.clamp_duration(10) == P.MAX_DURATION_S
    assert P.clamp_duration(0.25) == 0.25
    assert P.clamp_duration(-3) == 0.0
    assert P.clamp_duration("x") == 0.0
    assert P.clamp_duration(math.nan) == 0.0
