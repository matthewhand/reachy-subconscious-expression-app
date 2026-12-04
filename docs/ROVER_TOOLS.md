# Rover tools for the voice and chat model (#268)

The 6WD chassis under Reachy is a hoverboard-style base: two wheel sides, no tilt balance.
The conv/voice model gets five normal tools in `core.ALL_TOOLS`. They are installed per
session next to the camera and sleep tools (`conscious/conv_rover_tool.py`) and removed when
the session ends. They talk to the chassis ESP32 over USB serial. Stock firmware supports
read-only queries and stop. Motion requires the paired charging-interlock
firmware, an explicitly configured chassis by-id path, and the human gate.

| Tool | Kind | What it does |
|---|---|---|
| `rover_status` | read-only | link state, motion gate state, battery, wheel speeds, tilt (`T:130`) |
| `rover_battery` | read-only | battery voltage and ok/low/critical (`T:130`) |
| `rover_imu` | read-only | roll, pitch, yaw, acceleration, temperature (`T:126`) |
| `rover_drive` | gated | forward, backward, left, right for at most 1 s at at most 0.10 m/s |
| `rover_stop` | always allowed | PWM zero, then speed zero twice |

## The motion gate

Disabled by default. Only a person can arm it, from a terminal on the robot:

```bash
python -m reachy_subconscious_expression_app.rover.gate arm 60 --moves 3   # needs a real tty (ssh -t)
python -m reachy_subconscious_expression_app.rover.gate status
python -m reachy_subconscious_expression_app.rover.gate disarm
```

* A grant is a short window (max 120 s) and a small move budget (max 10). Each `rover_drive`
  spends one move. Window and budget are clamped when arming and re-checked on every read,
  so editing the file cannot widen them.
* The grant file is `rover_gate` in `core/ephemeral_paths.py` (`REACHY_ROVER_GATE_FILE`, default
  under `/tmp`, so a reboot disarms it). It must be a regular file owned by the service user.
* `arm` refuses without a terminal unless `REACHY_ROVER_ARM_ALLOW_NONTTY=1`. No model tool,
  dashboard route or user setting arms it; a test checks that the tool modules never call `arm`.
* The gate disarms on any failed or cancelled move and when the session ends.
* `REACHY_ROVER_DISABLE=1` removes the rover tools entirely.

## Hard limits (in code, below the tools)

* The stock allowlist permits `T:126`, `T:130`, and stop. The charging
  adapter additionally checks `T:432` and sends guarded `T:1` requests. See
  [Rover charging interlock](ROVER_CHARGE.md). Hotspot changes stay with the
  optional startup helper (#263).
* Each move is capped at 1 s. The link re-sends the speed every 0.2 s, starts an independent
  watchdog timer before the first motion write, and always ends with the stop sequence.
* A boot banner from the ESP32, a cancel, a write error or any exception stops the move.
* Before every move: gate open, no concurrent move, fresh `T:130` feedback, wheels at rest.
* Only a `/dev/serial/by-id/` path is accepted. Auto-detection can be used
  for read-only checks. Drive requires the explicit `UGV_ESP32_SERIAL_PORT`
  binding. Reachy's own motor bus is outside this path.
* The port opens with DTR and RTS asserted together and RTS released first, so no reset pulse.
  It is opened on first use, not at startup. Needs `pyserial` (the `rover` extra).

## Testing

`tests/unit/rover/` uses a fake serial port only. Nothing in the suite can move a motor.
Before any real motor test, put Reachy's webcam view up before, during and after.
