"""Daemon-managed ReachyMiniApp shell (M63): the framework-native deploy path.

Standalone (what is LIVE today), three systemd units run us: the folded app
(``reachy-subconscious-guardian.service`` → ``folded_app.main``, which opens
its own ``ReachyMini`` under the file motor_lock) plus the sidecar WebUI unit,
with credentials/env injected by systemd. This module is the ADDITIVE
framework-native alternative: the Reachy Mini daemon discovers
:class:`ReachySubconsciousExpressionApp` through the ``reachy_mini_apps`` entry-point
group, launches it as ``python -u -m reachy_subconscious_expression_app.main``,
and the framework's ``wrapped_run`` opens THE single ``ReachyMini`` and
injects it into :meth:`run` — under daemon management we must never open our
own connection (the daemon's ``RobotAppLock`` made us the one managed motor
owner; a second connection is exactly the dual-owner bug M62 killed).

What :meth:`run` reproduces from the systemd deployment, in-process:

  * the unit ``Environment=`` defaults + ``EnvironmentFile=-~/reachy-boot/.env``
    credential overlay (the daemon's env has none of it) — see
    :func:`_overlay_unit_env`;
  * the M22.6 ``ExecStartPre`` amixer unmute (best-effort);
  * the sidecar WebUI as an in-process uvicorn thread (the daemon won't start
    our webui unit), advertised to the daemon dashboard via
    ``custom_app_url`` — with the same M49.10 insecure-startup guard, except
    here a refusal degrades to "no WebUI" instead of killing the robot app;
  * the M62 folded shell itself, via :meth:`FoldedApp.run_injected` — which
    still takes our file motor_lock as the cross-deploy-mode mutex, so a
    still-enabled standalone deployment makes this app refuse cleanly instead
    of fighting for the motors.

The standalone path stays byte-for-byte what it was: nothing here is imported
by ``folded_app.main`` and the systemd units don't change. Cutover (disable
units, enable daemon mode, HF publish) is user-gated and documented in
reachy-boot, not performed by code.
"""

from __future__ import annotations

import logging
import os
import subprocess
import threading

from reachy_mini.apps.app import ReachyMiniApp
from reachy_mini.reachy_mini import ReachyMini

from .core.ephemeral_paths import default_for

log = logging.getLogger("daemon-app")

# Mirror of the systemd unit env (reachy-subconscious-guardian.service +
# the webui unit's WEBUI_PORT). Applied with setdefault semantics: a value
# already present in the daemon's env (or exported by the operator) wins.
UNIT_ENV_DEFAULTS: dict[str, str] = {
    "IDLE_SLEEP_SECONDS": "300",
    # String defaults for setdefault — same registry defaults as path_for.
    "REACHY_DESIRES_PATH": str(default_for("desires")),
    "REACHY_ACTIVITY_FILE": str(default_for("activity")),
    "REACHY_CONV_INSTANCE_PATH":
        "/venvs/apps_venv/lib/python3.12/site-packages/"
        "reachy_mini_conversation_app",
    "EXPRESS_LLM_MODE": "instructor",
    # Ambient-expression cadence (reachy-boot MODIFICATIONS.md mod #5).
    "EXPRESS_WORD_THRESHOLD": "11",
    "WEBUI_PORT": "8082",
}


def _overlay_unit_env() -> None:
    """Reproduce the unit's env wiring inside the daemon-spawned process.

    Precedence (highest first): the process env we were launched with →
    ``~/reachy-boot/.env`` (the M16 WebUI-managed credentials file the units
    load via ``EnvironmentFile=-``) → :data:`UNIT_ENV_DEFAULTS`. ``.env`` keys
    are filtered through :func:`credentials.is_safe_key` — the write path
    already rejects unsafe keys, but we re-check on load so a hand-edited file
    can't hijack PATH/LD_PRELOAD/… in the robot process. Best-effort: a
    missing/unreadable .env must never block boot (the units use ``-`` for
    the same reason).
    """
    try:
        from .core.credentials import is_safe_key, read_env_file

        for key, value in read_env_file().items():
            if is_safe_key(key):
                os.environ.setdefault(key, value)
    except Exception:
        log.exception(".env credential overlay failed (non-fatal)")
    for key, value in UNIT_ENV_DEFAULTS.items():
        os.environ.setdefault(key, value)


def _best_effort_unmute() -> None:
    """M22.6 parity: ensure audible on every (re)start.

    The standalone unit does this via ``ExecStartPre=-/usr/bin/amixer …`` so a
    prior mute can't silence the boot announce; under daemon management there
    is no ExecStartPre, so we do it here. ``-`` semantics preserved: any
    failure (no amixer, no sound card) is logged and ignored.
    """
    try:
        subprocess.run(
            ["/usr/bin/amixer", "-q", "sset", "PCM", "100%", "unmute"],
            check=False, timeout=10,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
    except Exception:
        log.warning("amixer unmute failed (non-fatal)", exc_info=True)


def _start_webui() -> tuple[object, threading.Thread] | None:
    """Start the full sidecar WebUI as an in-process uvicorn thread.

    Returns ``(server, thread)`` for :func:`_stop_webui`, or ``None`` when the
    WebUI was not started (disabled via ``REACHY_APP_WEBUI=0``, refused by the
    M49.10 auth guard, or uvicorn failed to come up). All failure modes
    degrade to "robot runs without its dashboard" — the WebUI must never take
    the robot app down with it.
    """
    if os.environ.get("REACHY_APP_WEBUI", "1").strip().lower() in (
        "0", "false", "no", "off",
    ):
        log.info("in-process WebUI disabled via REACHY_APP_WEBUI")
        return None
    host = os.environ.get("WEBUI_HOST", "0.0.0.0")
    port = int(os.environ.get("WEBUI_PORT", "8082"))
    try:
        from .webui.auth import InsecureStartupError, assert_safe_startup

        try:
            assert_safe_startup(host)
        except InsecureStartupError as e:
            # Same guard as `python -m …webui`, different blast radius: the
            # standalone webui process exits 2; here we skip the WebUI but
            # keep the robot app alive (never expose an unauthed LAN surface,
            # never brick the robot over its dashboard).
            log.error(
                "INSECURE STARTUP REFUSED — in-process WebUI not started: %s",
                e,
            )
            return None

        import uvicorn

        from .webui.server import app as webui_app

        config = uvicorn.Config(
            webui_app, host=host, port=port, log_level="info",
        )
        server = uvicorn.Server(config)
        thread = threading.Thread(
            target=server.run, name="webui", daemon=True,
        )
        thread.start()
        log.info("in-process WebUI starting on http://%s:%d", host, port)
        try:
            from .webui.tls import resolve_bind
            tls = resolve_bind()
        except Exception:
            log.exception("WebUI TLS resolve failed (HTTP still up)")
            tls = None
        if tls is not None:
            try:
                https_cfg = uvicorn.Config(
                    webui_app, host=host, port=tls.port, log_level="info",
                    ssl_certfile=str(tls.certfile),
                    ssl_keyfile=str(tls.keyfile),
                )
                https_server = uvicorn.Server(https_cfg)
                https_thread = threading.Thread(
                    target=https_server.run, name="webui-https", daemon=True,
                )
                https_thread.start()
                server._tls_peers = [(https_server, https_thread)]  # type: ignore[attr-defined]
                log.info(
                    "in-process WebUI HTTPS on https://%s:%d cert=%s",
                    host, tls.port, tls.certfile,
                )
            except Exception:
                log.exception("in-process WebUI HTTPS failed (HTTP still up)")
        return server, thread
    except Exception:
        log.exception("in-process WebUI failed to start (non-fatal)")
        return None


def _stop_webui(handle: tuple[object, threading.Thread] | None) -> None:
    """Signal the uvicorn thread to exit and reap it (best-effort)."""
    if handle is None:
        return
    server, thread = handle
    try:
        for peer, peer_thread in getattr(server, "_tls_peers", []) or []:
            try:
                peer.should_exit = True
                peer_thread.join(timeout=5.0)
            except Exception:
                log.debug("WebUI HTTPS shutdown peer failed", exc_info=True)
        server.should_exit = True  # type: ignore[attr-defined]
        thread.join(timeout=10.0)
        if thread.is_alive():
            log.warning("WebUI thread did not exit within 10s")
    except Exception:
        log.exception("WebUI shutdown failed (non-fatal)")


class ReachySubconsciousExpressionApp(ReachyMiniApp):
    """Reachy Mini Apps entry point for the subconscious-expression app."""

    # Where the daemon dashboard links to: our full in-process WebUI (started
    # by run(), not by the framework — hence dont_start_webserver, which also
    # keeps the framework from racing us for the port with its static stub).
    custom_app_url: str | None = "http://0.0.0.0:8082/"
    dont_start_webserver: bool = True

    def run(self, reachy_mini: ReachyMini, stop_event: threading.Event) -> None:
        """Serve the folded app on the daemon-injected connection.

        ``reachy_mini`` is opened/closed by the framework's ``wrapped_run`` —
        we only borrow it. ``stop_event`` is the daemon's stop signal (set on
        SIGINT / dashboard stop); it is bridged to :meth:`FoldedApp.stop`,
        whose guardian teardown puts the robot at rest before we return and
        the framework closes the connection + restores the default pose.
        """
        _overlay_unit_env()
        _best_effort_unmute()

        # Lazy import: entry-point discovery (`ep.load()`) imports this module
        # to read custom_app_url and must stay cheap/side-effect-free; the
        # folded shell drags in the guardian + conv + tts stacks.
        from . import folded_app as folded_mod

        shell = folded_mod.FoldedApp()

        def _bridge_stop() -> None:
            stop_event.wait()
            log.info("daemon stop_event set; stopping folded shell")
            shell.stop()

        bridge = threading.Thread(
            target=_bridge_stop, name="daemon-stop-bridge", daemon=True,
        )
        bridge.start()

        webui = _start_webui()
        try:
            rc = shell.run_injected(reachy_mini)
        finally:
            _stop_webui(webui)
        if rc != 0:
            # Surface the failure to the daemon (wrapped_run records the
            # traceback and the app shows as errored) instead of dying "clean".
            raise RuntimeError(
                f"folded shell exited rc={rc}"
                + (" (motor lock held — standalone deploy still live?)"
                   if rc == 3 else "")
            )


def main() -> None:
    """Entry for `python -u -m reachy_subconscious_expression_app.main` —
    exactly how the daemon's app manager launches a discovered app.

    The daemon stops an app with SIGINT and a grace timeout before kill. The
    default KeyboardInterrupt would tear through ``guardian.run()`` mid-loop
    and skip the subconscious motor teardown, so (like ``folded_app.main``) we
    convert SIGINT/SIGTERM into the framework ``stop_event`` and let the
    guardian unwind gracefully inside the grace window.
    """
    import signal

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
    )
    app = ReachySubconsciousExpressionApp()

    def _handler(signum: int, frame: object) -> None:
        log.info("got signal %s; stopping", signum)
        app.stop()

    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)
    app.wrapped_run()


if __name__ == "__main__":
    main()
