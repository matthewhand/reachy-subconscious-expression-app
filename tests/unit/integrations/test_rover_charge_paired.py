"""Cross-language UART contract against the native firmware fixture."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time

import pytest

from reachy_subconscious_expression_app.integrations import rover_charge, rover_wifi


@pytest.mark.parametrize("drive_code", [1, 13])
def test_python_adapter_and_firmware_survive_replug_and_write_race(drive_code):
    executable = os.environ.get("REACHY_CHARGE_FIRMWARE_FIXTURE")
    if not executable:
        pytest.skip("requires the separately compiled charge firmware fixture")
    serial = pytest.importorskip("serial")
    import pty
    import tty

    master, slave = pty.openpty()
    tty.setraw(slave)
    process = subprocess.Popen(
        [executable, "--serial-fixture"], stdin=master, stdout=master,
        stderr=subprocess.PIPE,
    )
    os.close(master)
    stop = threading.Event()
    try:
        with rover_wifi.open_chassis(serial, os.ttyname(slave), stop) as link:
            session = rover_charge.ChargeSession(link, stop)

            def pwm():
                link.write(b"@pwm\n")
                reply = rover_wifi._reply(link, stop, -1)
                assert reply is not None
                return reply["left"], reply["right"]

            def move(intent):
                if drive_code == 13:
                    session.write_velocity(intent, 0.1, 0.0)
                else:
                    session.write_speed_step(
                        intent.status, 0.1, 0.1, deadline=time.monotonic() + 0.5,
                        clock=time.monotonic,
                    )

            move(session.capture_intent())
            assert all(pwm())
            before_trip = session.capture_intent()
            link.write(b"@plug\n")
            assert session.read_status().state == "connected"
            assert pwm() == (0, 0)
            link.write(b"@unplug\n")
            assert session.read_status().epoch != before_trip.status.epoch
            with pytest.raises(rover_charge.DriveRefused, match="changed"):
                move(before_trip)
            assert pwm() == (0, 0)

            raw_write = link.write

            def insert_before_drive(payload):
                if payload.startswith(b"{"):
                    cmd = json.loads(payload)
                    if cmd["T"] == drive_code and (cmd.get("X") or cmd.get("L")):
                        raw_write(b"@plug\n")
                return raw_write(payload)

            link.write = insert_before_drive
            with pytest.raises(rover_charge.DriveRefused, match="refused or unconfirmed"):
                move(session.capture_intent())
            assert pwm() == (0, 0)
            session.stop_wheels()
            assert pwm() == (0, 0)
    finally:
        os.close(slave)
        process.terminate()
        _, err = process.communicate(timeout=3)
        assert b"AddressSanitizer" not in err and b"runtime error" not in err, err
