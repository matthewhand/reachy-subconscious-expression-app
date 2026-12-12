"""WebUI route modules (M53 split of the former monolithic ``server.py``).

Each module exposes a single ``register(app)`` entry point that attaches its
route handlers to the passed-in FastAPI ``app`` via ``@app.<method>``
decorators — byte-identical to how they were declared inline in
``server.py`` before M53. ``server.py`` calls these in route-declaration
order from the bottom of the module (after the app, middleware, shared
helpers and constants all exist), so each ``register`` body can resolve the
fully-initialised ``server`` module via a function-local
``from .. import server``.

PURE refactor: no route path / method / status-code / dependency / tag /
response-model changed; the assembled ``app`` and every importable name on
``server`` are preserved.
"""

from __future__ import annotations

from . import (
    home,
    split,
    state,
    behaviours,
    ws,
    config_tabs,
    mcp_bridges,
    credentials,
    agents,
    primitives,
    notifications,
    control,
    guard_stream,
    guard_gallery,
    config,
    diary,
    settings,
    motors,
    express,
    routing,
    express_page,
    integrations,
    llm,
    glance,
    lab,
    schedule,
    services_status,
    voice_profiles,
    workspace,
    realtime,
    health_panel,
)


def register_all(app) -> None:
    """Attach every router group to ``app`` in route-declaration order.

    Order mirrors the original top-to-bottom declaration order in
    ``server.py`` so the resulting ``app.routes`` table is identical (the
    one exception: the ``/api`` landing endpoint is registered at server
    import time and now precedes the routes below — no path overlaps, so
    matching is unaffected). The request-validation exception handler and
    OpenAPI override remain in ``server.py`` and are wired there.
    """
    home.register(app)
    split.register(app)
    state.register(app)
    behaviours.register(app)
    ws.register(app)
    config_tabs.register(app)
    mcp_bridges.register(app)
    notifications.register(app)
    primitives.register(app)
    control.register(app)
    guard_stream.register(app)
    guard_gallery.register(app)
    credentials.register(app)
    agents.register(app)
    config.register(app)
    diary.register(app)
    settings.register(app)
    motors.register(app)
    express.register(app)
    routing.register(app)
    express_page.register(app)
    integrations.register(app)
    llm.register(app)
    glance.register(app)
    lab.register(app)
    schedule.register(app)
    services_status.register(app)
    voice_profiles.register(app)
    workspace.register(app)
    realtime.register(app)
    health_panel.register(app)
