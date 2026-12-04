# ESP32 hotspot shutdown at Reachy app startup

The optional startup worker supports the Rover 6WD chassis connected by USB.
It runs through the folded app in both standalone and daemon-managed modes.
The default is disabled.

Install the app with its rover extra in the chosen deployment environment.
Enable the feature with UGV_ESP32_WIFI_STOP_ON_START=1 and set
UGV_ESP32_SERIAL_PORT to the chassis controller's stable /dev/serial/by-id/
path. Select the chassis entry from the device listing. Each separate controller
needs its own integration.

The worker opens the selected serial device exclusively at 115200 baud, with
DTR and RTS low. It requires valid T:1001 chassis telemetry in response to
T:130, then sends {"T":408}. On firmware with T:431 support it checks the
T:1431 response for ap:0. Other firmware is logged as sent but unverified.

Unavailable or silent controllers are retried every five seconds for a
60-second startup window. The worker releases the port after the attempt.
App shutdown cancels the worker and closes the connection. An existing serial
owner must release the device before this startup helper can use it.

This is a session setting. The firmware's saved boot behaviour controls whether
its recovery hotspot appears after a power cycle. The worker starts again with
the next app run. Reconnecting or restarting the ESP32 later requires a new app
startup attempt.

This feature has offline tests only. All five hardware holds remain in place.
Deployment and physical acceptance are pending.

The command is documented in the
[Waveshare sub-controller command set](https://www.waveshare.com/wiki/08_Sub-controller_JSON_Command_Set).


## Chassis identification and ESP-NOW bench plan

| Chassis | Retained link evidence | Firmware and AP evidence |
| --- | --- | --- |
| Rover 6WD | The enumerated audio/serial hub has returned no chassis telemetry. Identify the ESP32 service port independently. | Installed version and AP state unknown. The staged ESP32 status-profile build supports a wired AP-state readback. |
| Beast | The Pi's existing chassis UART returned battery and stationary wheel feedback. | Installed chassis and separate arm firmware are unidentified. A host log records forwarding the session AP-off request. It does not confirm an MCU acknowledgment or beacon disappearance. |
| RaspRover | The Pi's existing chassis UART returned battery and stationary wheel feedback. | Installed revision and AP state unknown. A local source checkout does not establish the installed image. |

The ESP-NOW candidate is a **status-only** 6WD receiver and a dedicated USB
gateway with three peer slots. It uses encrypted unicast, per-peer link and
HMAC keys, addressed requests, fresh nonces and a short challenge lifetime.
Pairing, RF behavior and both 4WD receiver variants still require qualification.
Keep the wired connection available. Record board and firmware identity, AP
BSSID and channel, and a matched recovery image before any separately approved
flash. Confirm AP suppression with a known reference beacon and successful
addressed status polls; verify the wired fallback with the gateway unavailable.
The hoverboard remains a DIY concept.
