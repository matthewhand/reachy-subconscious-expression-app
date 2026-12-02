# Hosted demo

Preview Glance, Lab and Settings with a simulated Reachy Mini. The demo runs
its own WebUI application. It reuses the page templates and assets and serves
a small set of mock control and status endpoints.

Run locally with the package installed.

```bash
python -m reachy_subconscious_expression_app.webui --demo
```

Open http://127.0.0.1:8082/glance. Setting `REACHY_DEMO=1` selects the same
application. The demo binds to loopback by default. Pass `--host` and
`--port` explicitly to change the listener.

Sleep, Statue, Animated, Guard, chat, volume, listening and e-stop use
in-memory state shared by visitors to that instance. Restarting the demo
resets it. E-stop stays latched until explicitly cleared in the demo.
The camera returns bundled pose images. Settings offers a simulated power selector.
In Lab, Deck controls the simulated robot, Rhythm edits a timeline, and Mood
Pad plays recorded waypoints on the avatar. Copilot saves its preview in browser
storage. Reset it from the Copilot drawer. Credential inputs and hardware-only
actions are available in the installed operator interface.

The demo does not load the live WebUI, guardian, daemon or integrations. It
does not need XDG, IPC, robot configuration or credential files. Do not
mount the robot's storage or devices in the demo container. Use the bundled
images in screenshots.

## Docker

```bash
docker build -t reachy-demo -f Dockerfile.demo .
docker run --rm -p 127.0.0.1:8082:8082 reachy-demo
```

The demo is unauthenticated and serves HTTP. For a hosted preview, terminate
HTTPS at the host proxy. The image listens on 8082 by default. If your host
requires another port, pass `--host 0.0.0.0 --port 7860` after the image
name and publish that port. Visitors can see and change the same simulated state.
