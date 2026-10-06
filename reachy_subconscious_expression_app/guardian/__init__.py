"""Guardian — app's main thread; lifecycle owner.

Owns:
- the StateMachine (writes SLEEPING ↔ IDLE)
- the SubconsciousService thread (spawns/stops)
- the WakeWordListener thread (always alive while guardian is alive)
- the inactivity watchdog

Does NOT own the conscious thread (that's the conv app, managed by systemd
in M11). The guardian signals "wake conscious / sleep conscious" via hooks
that M11 wires to `systemctl start/stop reachy-mini-conversation`.
"""
