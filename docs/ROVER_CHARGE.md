# Rover charging interlock

The charge detector and wheel lock are tracked in [ugv_rpi_private #44](https://github.com/matthewhand/ugv_rpi_private/issues/44). This app's Rover USB startup worker verifies chassis telemetry before using the selected serial by-id port. Optional charge monitoring shares that worker with hotspot shutdown, and it starts after hotspot shutdown releases the port. Both features retain the same stop and cleanup event.

With charge monitoring configured, the protected `GET /state` snapshot includes `rover_charge` and Workspace shows it in Inspector. The monitor makes only telemetry queries. Its tmpfs snapshot expires after 1.5 seconds, and Workspace expires a last clear display if polling stalls. The snapshot contains state, lock and message fields. Keep the monitor optional and unset `UGV_ESP32_CHARGE_MONITOR` until the verified chassis path and hardware acceptance are available. A future approved monitor run needs the optional `rover` Python dependency and the existing `UGV_ESP32_SERIAL_PORT` by-id setting.

## USB contract

- Chassis identification is the existing `T:130` request for valid `T:1001` telemetry.
- `T:432` includes a unique nonzero `request_id`. The candidate answers `T:1432` with the same ID and the charge state, lock, boot ID, and unplug epoch.
- The voice/chat wheel tool snapshots boot and unplug epoch before reading stationary wheel feedback. Every nonzero refresh rechecks the same pair under the original bounded move. Missing, malformed, locked, or changed status refuses drive. A new plug cycle requires new operator input.
- Chassis firmware checks the permit at wheel admission and gates physical PWM locally. Guarded `T:1` and `T:13` commands receive a correlated `T:1433` acknowledgment. Missing or refused acknowledgments trigger a best-effort stop.
- The human arming gate, short motion limits, and independent stop timer still apply. Zero commands remain available regardless of charge status. The Inspector has no wheel controls.
- The optional monitor is an exclusive diagnostic serial owner. Leave it disabled when using the separate voice/chat serial owner. A monitor reading is never used to grant motion.

## Physical evidence required

A successful `T:1001` identifies a responding chassis interface and includes
left and right wheel speed. USB enumeration and the rover display lighting up
establish device presence and power. An absolute wheel angle and a motor-driver
presence flag are absent from this reply.

Retained and repeated 6WD checks found only the accessory-style USB hub and no
chassis feedback. Verify the actual ESP32 connection and an answering
`T:130` query before supervising a wheel test. On the Rover 6WD, Beast and
RaspRover, qualify the plug detector with the charger unpowered and measure
both electrical cutoff and wheel stop. Keep #44 open for those receipts.

## Offline verification

Run the optional paired test with `REACHY_CHARGE_FIRMWARE_FIXTURE` set to the native executable built from the matching firmware checkout's `bench/tests/charge_interlock_test.cpp`. It drives the real Python adapter over a virtual serial port into the C++ firmware protocol with simulated PWM and detector readings. Its fixture-only plug, unplug and PWM inspection inputs exist only in that native executable.

The paired test checks a cable trip, rejection after reconnect, a trip between reading status and writing drive, and zero output after STOP. The browser suite uses synthetic state and checks both the default Workspace behavior and the read-only Inspector tile. All five hardware holds remain in place.
