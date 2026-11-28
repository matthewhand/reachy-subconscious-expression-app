---
title: Reachy Subconscious Expression
emoji: 🌒
colorFrom: indigo
colorTo: purple
sdk: static
pinned: false
short_description: Conversation, expression and operator controls for Reachy Mini
---

# Reachy Subconscious Expression

A Reachy Mini app that separates conversation, expression and guardian lifecycle. The browser UI provides mode controls, settings, history and status. Conversation providers, wake words, integrations and Guard behavior depend on the installation and configuration. This is not a verified drop-in replacement for the stock conversation app or a security alarm.

## Try the mocked UI (no robot)

On a development machine with Python 3.12:

```sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install .
python -m reachy_subconscious_expression_app.webui --demo
```

Open [Glance](http://127.0.0.1:8082/glance). The demo binds to loopback by default, uses synthetic state and bundled images, and does not use the live guardian, camera, microphone, motors or credentials. It is unauthenticated; don't expose it beyond loopback unintentionally. See [demo options](docs/DEMO.md).

## Robot installation is a separate operation

The wheel declares a `reachy_mini_apps` entry point. Installing it does not prove that the target daemon discovers or can run it. The robot environment supplies the Reachy SDK and hardware dependencies; the demo install above does not. For authorized operators, see [deployment](docs/DEPLOY.md), [daemon and Home Assistant diagnostics](docs/DAEMON_APP_STATUS.md), and [SDK compatibility evidence and limits](docs/SDK_ROS2_COMPATIBILITY.md). Use either the standalone guardian and WebUI sidecar or the daemon-managed app, never both. Do not launch the live WebUI as a substitute for the demo: it exposes operator controls.

## Status and development

- [Developer setup and off-robot checks](DEVELOPER.md) and [contributor guide](AGENTS.md)
- [Architecture](docs/ARCHITECTURE.html), [lifecycle](docs/STATE_MACHINE.md) and [operating modes](docs/OPERATIONAL_MODES.md)
- [Processing scopes](docs/PROCESSING_SCOPE.md) and [operator acceptance plan](docs/UAT_PLAN.md)

The offline suite exercises source behavior, installed-wheel assets and browser interactions. It does not establish live voice routing, real-device usability, safe hardware operation, SDK cutover, recovery or publication readiness. Keep live and simulated evidence separate. This repository is private; do not publish the tree or its history as-is.
