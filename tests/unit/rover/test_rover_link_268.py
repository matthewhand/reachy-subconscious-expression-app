"""RoverLink: serial transport with a watchdog. Mocked serial only; nothing moves."""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.rover import link as L
from reachy_subconscious_expression_app.rover import protocol as P

from .conftest import FB_1001, FB_1002, FakeSerial

BY_ID = "/dev/serial/by-id/usb-1a86_USB_Single_Serial_575E003470-if00"


class FakeTimer:
    """Captures the watchdog so tests can fire it by hand."""
    instances: list["FakeTimer"] = []

    def __init__(self, interval, fn):
        self.interval, self.fn = interval, fn
        self.started = self.cancelled = False
        self.daemon = False
        FakeTimer.instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


@pytest.fixture(autouse=True)
def _reset_timers():
    FakeTimer.instances.clear()


def make(fake_serial, clock, **kw):
    return L.RoverLink(BY_ID, serial_factory=lambda: fake_serial, clock=clock,
                       sleep=clock.sleep, timer_factory=FakeTimer, **kw)


# ---- port safety -----------------------------------------------------------


@pytest.mark.parametrize("bad", ["/dev/ttyAMA3", "/dev/ttyACM0", "/dev/serial/by-id/", "/dev/serial/by-id/../../ttyAMA3",
                                 "/dev/serial/by-id/a/b", "", "COM3", "/tmp/x"])
def test_only_a_by_id_path_is_accepted(bad):
    with pytest.raises(ValueError):
        L.validate_port(bad)


def test_by_id_path_accepted():
    assert L.validate_port(BY_ID) == BY_ID


def test_reachy_motor_bus_can_never_be_opened(fake_serial, clock):
    with pytest.raises(ValueError):
        L.RoverLink("/dev/ttyAMA3", serial_factory=lambda: fake_serial)
    assert fake_serial.is_open is False


def test_autodetect_needs_exactly_one_ch343(monkeypatch, tmp_path):
    d = tmp_path / "by-id"
    d.mkdir()
    monkeypatch.setattr(L, "BY_ID_DIR", str(d))
    monkeypatch.delenv("UGV_ESP32_SERIAL_PORT", raising=False)
    assert L.resolve_port() is None
    (d / "usb-1a86_USB_Single_Serial_AAA-if00").touch()
    assert L.resolve_port() == str(d / "usb-1a86_USB_Single_Serial_AAA-if00")
    (d / "usb-1a86_USB_Single_Serial_BBB-if00").touch()
    assert L.resolve_port() is None  # ambiguous: refuse to guess
    (d / "usb-Other_Thing-if00").touch()


def test_env_port_wins_and_is_validated(monkeypatch):
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", BY_ID)
    assert L.resolve_port() == BY_ID
    monkeypatch.setenv("UGV_ESP32_SERIAL_PORT", "/dev/ttyAMA3")
    with pytest.raises(ValueError):
        L.resolve_port()


# ---- open / close ----------------------------------------------------------


def test_open_is_exclusive_and_never_pulses_reset(fake_serial, clock):
    link = make(fake_serial, clock)
    link.open()
    assert fake_serial.opened_with == {"port": BY_ID, "exclusive": True}
    assert fake_serial.writes == []  # opening writes nothing
    # DTR and RTS are asserted together first, then RTS drops before DTR
    lines = fake_serial.line_log
    assert lines[:2] == [("dtr", True), ("rts", True)]
    assert lines[-2:] == [("rts", False), ("dtr", False)]


def test_close_stops_the_wheels_first(fake_serial, clock):
    link = make(fake_serial, clock)
    link.open()
    link.close()
    assert fake_serial.sent[0] == {"T": 11, "L": 0, "R": 0}
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}
    assert fake_serial.closed


def test_close_without_open_is_a_noop(fake_serial, clock):
    make(fake_serial, clock).close()
    assert fake_serial.writes == []


# ---- read-only queries -----------------------------------------------------


def test_feedback_query_sends_only_t130(fake_serial, clock):
    link = make(fake_serial, clock)
    fb = link.feedback()
    assert fake_serial.sent == [{"T": 130}]
    assert fb["v"] == 11.8 and fb["T"] == 1001


def test_imu_query_sends_only_t126(fake_serial, clock):
    link = make(fake_serial, clock)
    imu = link.imu()
    assert fake_serial.sent == [{"T": 126}]
    assert imu["T"] == 1002 and imu["az"] == 4096


def test_query_skips_noise_and_stale_lines(fake_serial, clock):
    fake_serial.replies[130] = [b"InfoPrint: hello\n", b'{"T":1001,"L":9,', b'{"T":1002,"r":0}\n', FB_1001]
    link = make(fake_serial, clock)
    assert link.feedback()["T"] == 1001


def test_query_discards_stale_buffer_before_asking(fake_serial, clock):
    link = make(fake_serial, clock)
    link.open()
    fake_serial.rx.append(b'{"T":1001,"L":9.9,"R":9.9,"v":1.0}\n')  # stale
    fb = link.feedback()
    assert fb["v"] == 11.8


def test_query_times_out_to_none(fake_serial, clock):
    fake_serial.replies = {}
    link = make(fake_serial, clock)
    assert link.feedback() is None
    assert clock.t >= 1000.0 + link.reply_timeout_s - 0.2


@pytest.mark.parametrize("noise", [FB_1002, b"unterminated chatter"])
def test_feedback_ignores_reply_after_continuous_serial_chatter(
    fake_serial, clock, monkeypatch, noise
):
    reads = []

    def flood_then_reply(*, size):
        assert size == L.MAX_SERIAL_LINE_BYTES
        reads.append(True)
        clock.sleep(0.03)
        return noise if len(reads) < 4 else FB_1001

    with monkeypatch.context() as patch:
        patch.setattr(fake_serial, "read_until", flood_then_reply)
        link = make(fake_serial, clock, reply_timeout_s=0.1)
        assert link.feedback() is None
        assert link.last_error == "no T:1001 reply from the chassis"
        assert fake_serial.sent == [{"T": 130}]
        assert len(reads) == 4

    assert link.feedback()["T"] == 1001
    assert link.last_error is None


def test_query_survives_boot_banner_lines(fake_serial, clock):
    fake_serial.replies[130] = [b"ets Jul 29 2019 12:21:46\n", FB_1001]
    link = make(fake_serial, clock)
    assert link.feedback()["T"] == 1001
    assert link.resets_seen == 1


def test_query_returns_none_when_port_missing(clock):
    def boom():
        raise OSError("no such device")
    link = L.RoverLink(BY_ID, serial_factory=boom, clock=clock, sleep=clock.sleep, timer_factory=FakeTimer)
    assert link.feedback() is None
    assert "no such device" in (link.last_error or "")


def test_optional_custom_firmware_frames_are_surfaced_but_never_requested(fake_serial, clock):
    fake_serial.replies[130] = [b'{"T":1420,"claimed":1,"fw":"mh-presence-0.1"}\n', FB_1001]
    link = make(fake_serial, clock)
    link.feedback()
    assert link.extensions().get(1420, {}).get("fw") == "mh-presence-0.1"
    assert fake_serial.sent_codes == [130]


# ---- driving ---------------------------------------------------------------


def test_drive_clamps_speed_and_duration_and_always_stops(fake_serial, clock):
    link = make(fake_serial, clock)
    res = link.drive(5.0, 5.0, 10.0)
    assert res["ok"] is True
    motion = [d for d in fake_serial.sent if d["T"] == 1 and (d["L"] or d["R"])]
    assert motion and all(abs(d["L"]) <= P.MAX_SPEED_MPS and abs(d["R"]) <= P.MAX_SPEED_MPS for d in motion)
    assert res["speed_l"] == res["speed_r"] == P.MAX_SPEED_MPS
    assert res["duration_s"] == P.MAX_DURATION_S
    # wall time spent driving never exceeds the per-command cap (plus one tick)
    assert sum(clock.sleeps) <= P.MAX_DURATION_S + 0.2
    # final writes are stop
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}
    assert {"T": 11, "L": 0, "R": 0} in fake_serial.sent[-4:]


def test_missing_detector_status_never_sends_nonzero_speed(fake_serial, clock):
    fake_serial.charge_epoch = None
    result = make(fake_serial, clock).drive(0.1, 0.1, 0.2)
    assert result["ok"] is False
    assert not any(frame["T"] == 1 and frame["L"] for frame in fake_serial.sent)
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}


def test_replug_during_move_cannot_refresh_original_command(fake_serial, clock):
    link = make(fake_serial, clock)

    def sleep_after_replug(seconds):
        clock.sleep(seconds)
        fake_serial.charge_epoch = 2

    link._sleep = sleep_after_replug
    result = link.drive(0.1, 0.1, 0.7)
    assert result["ok"] is False
    assert "interlock changed" in result["error"]
    commands = [frame for frame in fake_serial.sent if frame["T"] == 1 and frame["L"]]
    assert [cmd["charge_epoch"] for cmd in commands] == [1]
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}


def test_drive_refreshes_command_so_firmware_heartbeat_is_not_the_only_stop(fake_serial, clock):
    link = make(fake_serial, clock)
    link.drive(0.1, 0.1, 1.0)
    motion = [d for d in fake_serial.sent if d["T"] == 1 and d["L"]]
    assert len(motion) >= 2


def test_drive_arms_a_watchdog_that_stops_the_wheels(fake_serial, clock):
    link = make(fake_serial, clock)
    link.drive(0.05, 0.05, 0.3)
    wd = FakeTimer.instances[-1]
    assert wd.started and wd.cancelled
    assert wd.interval <= P.MAX_DURATION_S + 1.0
    fake_serial.writes.clear()
    wd.fn()  # the watchdog fires
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}


def test_watchdog_is_started_before_the_first_motion_write(fake_serial, clock):
    order = []
    orig_write = fake_serial.write

    def spy(data):
        order.append(("w", data))
        return orig_write(data)

    fake_serial.write = spy

    class T(FakeTimer):
        def start(self):
            order.append(("timer", None))
            super().start()

    link = L.RoverLink(BY_ID, serial_factory=lambda: fake_serial, clock=clock, sleep=clock.sleep, timer_factory=T)
    link.drive(0.05, 0.05, 0.2)
    first_motion = next(i for i, (k, d) in enumerate(order) if k == "w" and b'"T":1,' in d and b'"L":0.0,' not in d)
    assert order.index(("timer", None)) < first_motion


def test_drive_stops_if_sleep_raises(fake_serial, clock):
    def exploding_sleep(_s):
        raise RuntimeError("thread killed")
    link = L.RoverLink(BY_ID, serial_factory=lambda: fake_serial, clock=clock, sleep=exploding_sleep, timer_factory=FakeTimer)
    res = link.drive(0.05, 0.05, 0.5)
    assert res["ok"] is False
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}


def test_drive_stops_if_a_write_fails_midway(fake_serial, clock):
    fake_serial.fail_write_after = 2
    link = make(fake_serial, clock)
    res = link.drive(0.05, 0.05, 0.5)
    assert res["ok"] is False and "write" in res["error"].lower()
    fake_serial.fail_write_after = None
    # stop is retried on the next call and watchdog covers the failed one
    assert FakeTimer.instances[-1].cancelled or FakeTimer.instances[-1].started


def test_drive_aborts_on_esp32_reset(fake_serial, clock):
    link = make(fake_serial, clock)
    link.open()
    fake_serial.rx.append(b"rst:0x1 (POWERON_RESET),boot:0x13\n")
    res = link.drive(0.05, 0.05, 1.0)
    assert res["ok"] is False and "reset" in res["error"].lower()
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}
    assert sum(clock.sleeps) < 0.5


@pytest.mark.parametrize("during_move", [False, True])
def test_drive_drain_cuts_off_unterminated_serial_chatter(
    fake_serial, clock, monkeypatch, during_move
):
    reads = []

    def read_chatter(*, size):
        if during_move and not any(
            frame["T"] == 1 and frame["L"] for frame in fake_serial.sent
        ):
            return b""
        reads.append(size)
        clock.sleep(0.05)
        return b"x" * size

    def reject_unbounded_read():
        pytest.fail("drive drain must use a bounded serial read")

    with monkeypatch.context() as patch:
        patch.setattr(fake_serial, "read_until", read_chatter)
        patch.setattr(fake_serial, "readline", reject_unbounded_read)
        link = make(fake_serial, clock)
        result = link.drive(0.05, 0.05, 1.0)

    assert not result["ok"]
    assert "drain" in result["error"].lower()
    assert 1 <= len(reads) < 10
    assert all(size == L.MAX_SERIAL_LINE_BYTES for size in reads)
    motion = [frame for frame in fake_serial.sent if frame["T"] == 1 and frame["L"]]
    assert len(motion) == int(during_move)
    assert result["stopped"]
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}
    assert link.feedback()["T"] == 1001


def test_drive_drain_cuts_off_continuous_framed_telemetry(fake_serial, clock, monkeypatch):
    reads = []

    def read_telemetry(*, size):
        reads.append(size)
        return FB_1002

    monkeypatch.setattr(fake_serial, "read_until", read_telemetry)
    result = make(fake_serial, clock).drive(0.05, 0.05, 1.0)

    assert not result["ok"]
    assert "drain frame budget exhausted" == result["error"]
    assert reads == [L.MAX_SERIAL_LINE_BYTES] * 64
    assert fake_serial.sent_codes == [11, 1, 1]
    assert result["stopped"]


def test_drive_drain_stops_after_read_cancels(fake_serial, clock, monkeypatch):
    link = make(fake_serial, clock)
    reads = []

    def cancel_after_read(*, size):
        reads.append(size)
        link.cancel()
        return b"unexpected traffic"

    monkeypatch.setattr(fake_serial, "read_until", cancel_after_read)
    result = link.drive(0.05, 0.05, 1.0)

    assert not result["ok"]
    assert "cancel" in result["error"].lower()
    assert reads == [L.MAX_SERIAL_LINE_BYTES]
    assert fake_serial.sent_codes == [11, 1, 1]
    assert result["stopped"]


def test_drive_aborts_on_esp32_reset_during_move(fake_serial, clock, monkeypatch):
    write = fake_serial.write

    def write_then_reset(data):
        result = write(data)
        if fake_serial.sent[-1]["T"] == 1 and fake_serial.sent[-1]["L"]:
            fake_serial.rx.append(b"rst:0x1 (POWERON_RESET),boot:0x13\n")
        return result

    monkeypatch.setattr(fake_serial, "write", write_then_reset)
    link = make(fake_serial, clock)
    result = link.drive(0.05, 0.05, 1.0)

    assert not result["ok"]
    assert "reset" in result["error"].lower()
    assert result["stopped"]
    assert link.resets_seen == 1
    assert [c["L"] for c in fake_serial.sent if c["T"] == 1] == [0.05, 0.0, 0.0]


def test_cancel_interrupts_a_drive_and_stops(fake_serial, clock):
    link = make(fake_serial, clock)
    real_sleep = clock.sleep

    def cancelling_sleep(s):
        real_sleep(s)
        link.cancel()

    link._sleep = cancelling_sleep
    res = link.drive(0.05, 0.05, 1.0)
    assert res["ok"] is False and "cancel" in res["error"].lower()
    assert sum(clock.sleeps) < 0.5
    assert fake_serial.sent[-1] == {"T": 1, "L": 0.0, "R": 0.0}


def test_zero_duration_drive_sends_no_motion(fake_serial, clock):
    link = make(fake_serial, clock)
    res = link.drive(0.1, 0.1, 0)
    assert res["ok"] is False
    assert all(not (d["T"] == 1 and (d["L"] or d["R"])) for d in fake_serial.sent)


def test_stop_is_repeated_and_ordered(fake_serial, clock):
    link = make(fake_serial, clock)
    link.open()
    link.stop()
    codes = [(d["T"]) for d in fake_serial.sent]
    assert codes[0] == 11 and codes[-1] == 1
    assert codes.count(1) >= 2


def test_stop_never_raises_even_when_serial_is_broken(fake_serial, clock):
    fake_serial.fail_write_after = 0
    link = make(fake_serial, clock)
    link.open()
    assert link.stop() is False


def test_only_allowlisted_codes_ever_hit_the_wire(fake_serial, clock):
    link = make(fake_serial, clock)
    link.feedback()
    link.imu()
    link.drive(0.5, -0.5, 5)
    link.stop()
    link.close()
    assert set(fake_serial.sent_codes) <= {1, 11, 126, 130, 432}
    assert 401 not in fake_serial.sent_codes


def test_stop_with_the_port_closed_sends_nothing_and_does_not_open_it(fake_serial, clock):
    link = make(fake_serial, clock)
    assert link.stop() is True
    assert fake_serial.writes == [] and fake_serial.is_open is False


def test_open_closes_the_port_if_line_setup_fails(fake_serial, clock):
    class Flaky(type(fake_serial)):
        @property
        def rts(self):
            return self._rts

        @rts.setter
        def rts(self, v):
            if v is False:
                raise OSError("driver hiccup")
            self._rts = v

    s = Flaky()
    link = L.RoverLink(BY_ID, serial_factory=lambda: s, clock=clock, sleep=clock.sleep, timer_factory=FakeTimer)
    assert link.feedback() is None
    assert s.closed and link._ser is None
