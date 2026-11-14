"""M63 — daemon-managed ReachyMiniApp shell (`main.py`) + entry-point contract.

Everything here is offline: the daemon-injected `reachy_mini` is a sentinel,
the folded shell is faked at the module seam run() resolves it through, and
uvicorn never opens a socket. The contract under test:

  * the entry point in pyproject.toml loads to a ReachyMiniApp subclass
    (what the daemon's discovery + `python -u -m <module>` launch relies on);
  * run() hands the INJECTED connection to the folded shell and never
    constructs a ReachyMini of its own;
  * the daemon's stop_event triggers a clean shell stop (graceful teardown);
  * a non-zero shell rc surfaces as an exception (daemon marks app errored);
  * the systemd-unit env parity helpers behave (precedence, unsafe-key
    filter, best-effort failure modes);
  * the in-process WebUI degrades to "not started" rather than ever taking
    the robot app down.
"""

from __future__ import annotations

import threading
from pathlib import Path

import os

import pytest

pytest.importorskip("reachy_mini")

import reachy_subconscious_expression_app.main as app_mod
import reachy_subconscious_expression_app.folded_app as folded_mod
from reachy_subconscious_expression_app.core import credentials


# ---- entry-point registration ---------------------------------------------

_REPO_ROOT = Path(__file__).resolve().parents[3]
_EP_VALUE = ("reachy_subconscious_expression_app.main:"
             "ReachySubconsciousExpressionApp")


def test_pyproject_declares_reachy_mini_apps_entry_point():
    """The daemon discovers apps via the `reachy_mini_apps` entry-point group
    (reachy_mini/apps/sources/local_common_venv.py); without this stanza the
    app never shows up on the dashboard."""
    text = (_REPO_ROOT / "pyproject.toml").read_text()
    assert '[project.entry-points."reachy_mini_apps"]' in text
    assert f'reachy_subconscious_expression_app = "{_EP_VALUE}"' in text


def test_entry_point_value_loads_to_reachy_mini_app_subclass():
    """ep.load() is exactly what the daemon does to read custom_app_url —
    exercise the same resolution path without requiring a reinstall."""
    from importlib.metadata import EntryPoint

    from reachy_mini.apps.app import ReachyMiniApp

    ep = EntryPoint(
        name="reachy_subconscious_expression_app",
        value=_EP_VALUE,
        group="reachy_mini_apps",
    )
    cls = ep.load()
    assert cls is app_mod.ReachySubconsciousExpressionApp
    assert issubclass(cls, ReachyMiniApp)


def test_app_class_dashboard_attrs():
    """custom_app_url is what the daemon dashboard links to; we must ALSO
    suppress the framework's static-stub webserver or it would race our real
    WebUI for the same port."""
    cls = app_mod.ReachySubconsciousExpressionApp
    assert cls.custom_app_url == "http://0.0.0.0:8082/"
    assert cls.dont_start_webserver is True


def test_module_is_runnable_as_main():
    """The daemon launches `python -u -m reachy_subconscious_expression_app.main`
    — the module must expose a main() and the __main__ guard."""
    assert callable(app_mod.main)
    src = Path(app_mod.__file__).read_text()
    assert 'if __name__ == "__main__":' in src


# ---- run(): injected connection, stop_event, error surfacing ---------------

class _FakeShell:
    """Stands in for FoldedApp at the seam run() resolves it through."""

    last: "_FakeShell | None" = None

    def __init__(self, *, rc: int = 0, block: bool = False) -> None:
        self.rc = rc
        self.block = block
        self.stopped = threading.Event()
        self.served_reachy: object | None = None
        _FakeShell.last = self

    def run_injected(self, reachy: object, *, lock_already_held=False) -> int:
        assert lock_already_held
        self.served_reachy = reachy
        if self.block:
            assert self.stopped.wait(timeout=10.0), "stop() never arrived"
        return self.rc

    def stop(self) -> None:
        self.stopped.set()


def _quiet_app(monkeypatch, shell_factory):
    """Build an app instance with every side-effecting helper stubbed and the
    folded shell replaced by `shell_factory` (resolved late, like run() does)."""
    calls = []
    monkeypatch.setattr(
        app_mod, "_overlay_unit_env", lambda: calls.append("env"))
    monkeypatch.setattr(
        app_mod, "_best_effort_unmute", lambda: calls.append("unmute"))
    monkeypatch.setattr(
        app_mod, "_start_webui", lambda: calls.append("webui-start") or None)
    monkeypatch.setattr(
        app_mod, "_stop_webui", lambda h: calls.append("webui-stop"))
    monkeypatch.setattr(folded_mod, "FoldedApp", shell_factory)
    app = app_mod.ReachySubconsciousExpressionApp()
    app._motor_lock_thread = threading.get_ident()
    return app, calls


def test_run_serves_on_the_injected_connection_only(monkeypatch):
    """The framework owns the single ReachyMini; run() must pass that exact
    handle through and never construct its own."""
    import reachy_mini

    def _forbidden(*a, **k):
        raise AssertionError("daemon-managed run() constructed its own ReachyMini")

    monkeypatch.setattr(reachy_mini, "ReachyMini", _forbidden)
    app, calls = _quiet_app(monkeypatch, _FakeShell)

    injected = object()
    app.run(injected, threading.Event())

    assert _FakeShell.last is not None
    assert _FakeShell.last.served_reachy is injected
    # Unit-parity helpers ran before serving; webui stopped after.
    assert calls == ["unmute", "webui-start", "webui-stop"]


def test_run_stop_event_triggers_clean_shutdown(monkeypatch):
    """The daemon sets stop_event (SIGINT path); the bridge thread must turn
    that into shell.stop() so the guardian unwinds gracefully."""
    app, _ = _quiet_app(
        monkeypatch, lambda: _FakeShell(block=True))

    stop_event = threading.Event()
    done = threading.Event()

    def _target():
        app._motor_lock_thread = threading.get_ident()
        app.run(object(), stop_event)
        done.set()

    t = threading.Thread(target=_target, daemon=True)
    t.start()
    # The shell is blocking until stop() — prove the bridge is what frees it.
    assert not done.wait(timeout=0.2)
    stop_event.set()
    assert done.wait(timeout=10.0), "run() did not exit after stop_event"
    assert _FakeShell.last is not None and _FakeShell.last.stopped.is_set()


@pytest.mark.parametrize("rc,needle", [(3, "motor lock"), (2, "rc=2")])
def test_run_raises_on_nonzero_shell_rc(monkeypatch, rc, needle):
    """A failed shell must surface as an exception so wrapped_run records it
    and the daemon shows the app as errored — not a silent 'clean' exit."""
    app, _ = _quiet_app(monkeypatch, lambda: _FakeShell(rc=rc))
    with pytest.raises(RuntimeError, match=needle):
        app.run(object(), threading.Event())


def test_run_stops_webui_even_when_shell_fails(monkeypatch):
    app, calls = _quiet_app(monkeypatch, lambda: _FakeShell(rc=2))
    with pytest.raises(RuntimeError):
        app.run(object(), threading.Event())
    assert "webui-stop" in calls


# ---- _overlay_unit_env: systemd-unit parity --------------------------------

_ALL_KEYS = list(app_mod.UNIT_ENV_DEFAULTS) + ["HF_TOKEN", "LD_PRELOAD"]


@pytest.fixture
def clean_env(monkeypatch):
    """Snapshot-and-restore every key the overlay may touch. monkeypatch
    alone is NOT enough: delenv(raising=False) on an ABSENT key records
    nothing, and the code under test mutates os.environ directly — so a
    key like HF_TOKEN written by the overlay leaked into the rest of the
    suite (broke test_llm_models' no-token 400). Restore unconditionally."""
    saved = {k: os.environ.get(k) for k in _ALL_KEYS}
    for k in _ALL_KEYS:
        os.environ.pop(k, None)
    yield monkeypatch
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


def test_overlay_applies_unit_defaults(clean_env, tmp_path):
    clean_env.setattr(credentials, "DEFAULT_ENV_FILE", tmp_path / "absent.env")
    app_mod._overlay_unit_env()
    import os
    assert os.environ["IDLE_SLEEP_SECONDS"] == "300"
    assert os.environ["EXPRESS_WORD_THRESHOLD"] == "11"
    assert os.environ["REACHY_CONV_INSTANCE_PATH"].endswith(
        "reachy_mini_conversation_app")


def test_overlay_env_file_beats_defaults_but_not_process_env(clean_env, tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text(
        "HF_TOKEN=from-file\n"
        "IDLE_SLEEP_SECONDS=60\n"
        "EXPRESS_LLM_MODE=raw\n"
    )
    clean_env.setattr(credentials, "DEFAULT_ENV_FILE", env_file)
    clean_env.setenv("EXPRESS_LLM_MODE", "instructor")  # operator export wins
    app_mod._overlay_unit_env()
    import os
    assert os.environ["HF_TOKEN"] == "from-file"
    assert os.environ["IDLE_SLEEP_SECONDS"] == "60"      # .env beats default
    assert os.environ["EXPRESS_LLM_MODE"] == "instructor"  # env beats .env


def test_overlay_filters_unsafe_env_file_keys(clean_env, tmp_path):
    """A hand-edited .env must not be able to hijack the loader path of the
    robot process (the WebUI write path already rejects these keys)."""
    env_file = tmp_path / ".env"
    env_file.write_text("LD_PRELOAD=/tmp/evil.so\nHF_TOKEN=ok\n")
    clean_env.setattr(credentials, "DEFAULT_ENV_FILE", env_file)
    app_mod._overlay_unit_env()
    import os
    assert "LD_PRELOAD" not in os.environ
    assert os.environ["HF_TOKEN"] == "ok"


def test_overlay_survives_env_read_failure(clean_env, monkeypatch):
    """EnvironmentFile=- semantics: a broken .env never blocks boot."""
    def _boom(path=None):
        raise OSError("unreadable")

    monkeypatch.setattr(credentials, "read_env_file", _boom)
    app_mod._overlay_unit_env()
    import os
    assert os.environ["IDLE_SLEEP_SECONDS"] == "300"  # defaults still applied


# ---- _best_effort_unmute: M22.6 parity -------------------------------------

def test_unmute_invokes_amixer(monkeypatch):
    seen = {}

    def _fake_run(cmd, **kwargs):
        seen["cmd"] = cmd
        seen["check"] = kwargs.get("check")

    monkeypatch.setattr(app_mod.subprocess, "run", _fake_run)
    app_mod._best_effort_unmute()
    assert seen["cmd"][:1] == ["/usr/bin/amixer"]
    assert "unmute" in seen["cmd"]
    assert seen["check"] is False  # `-` ExecStartPre semantics: never fatal


def test_unmute_swallows_failure(monkeypatch):
    attempts = []

    def _boom(cmd, **kwargs):
        attempts.append(cmd)
        raise FileNotFoundError("no amixer on this box")

    monkeypatch.setattr(app_mod.subprocess, "run", _boom)
    app_mod._best_effort_unmute()  # must not raise
    assert attempts  # it actually tried to unmute; the failure was swallowed


# ---- _start_webui / _stop_webui --------------------------------------------

class _FakeUvicornServer:
    def __init__(self, config):
        self.config = config
        self.should_exit = False
        self._exited = threading.Event()

    def run(self):
        while not self.should_exit:
            self._exited.wait(0.01)


def _patch_uvicorn(monkeypatch):
    import uvicorn

    configs = []

    class _FakeConfig:
        def __init__(self, app, host=None, port=None, **kwargs):
            self.app, self.host, self.port = app, host, port
            configs.append(self)

    monkeypatch.setattr(uvicorn, "Config", _FakeConfig)
    monkeypatch.setattr(uvicorn, "Server", _FakeUvicornServer)
    return configs


def test_start_webui_disabled_via_env(monkeypatch):
    monkeypatch.setenv("REACHY_APP_WEBUI", "0")
    assert app_mod._start_webui() is None


def test_start_webui_refuses_insecure_startup(monkeypatch):
    """M49.10 guard, daemon-mode blast radius: skip the WebUI, keep the robot."""
    from reachy_subconscious_expression_app.webui import auth as webui_auth

    monkeypatch.delenv("REACHY_APP_WEBUI", raising=False)

    def _refuse(host):
        raise webui_auth.InsecureStartupError("LAN-exposed without a token")

    monkeypatch.setattr(webui_auth, "assert_safe_startup", _refuse)
    assert app_mod._start_webui() is None


def test_start_and_stop_webui_threaded(monkeypatch):
    from reachy_subconscious_expression_app.webui import auth as webui_auth

    monkeypatch.delenv("REACHY_APP_WEBUI", raising=False)
    monkeypatch.setenv("WEBUI_HOST", "127.0.0.1")
    monkeypatch.setenv("WEBUI_PORT", "18082")
    monkeypatch.setattr(webui_auth, "assert_safe_startup", lambda host: None)
    configs = _patch_uvicorn(monkeypatch)

    handle = app_mod._start_webui()
    assert handle is not None
    server, thread = handle
    assert thread.is_alive()
    # Serves OUR full webui app on the unit's host/port env.
    from reachy_subconscious_expression_app.webui.server import app as webui_app
    assert configs[0].app is webui_app
    assert (configs[0].host, configs[0].port) == ("127.0.0.1", 18082)

    app_mod._stop_webui(handle)
    thread.join(timeout=5.0)
    assert not thread.is_alive()
    assert server.should_exit is True


def test_start_webui_failure_is_non_fatal(monkeypatch):
    from reachy_subconscious_expression_app.webui import auth as webui_auth

    monkeypatch.delenv("REACHY_APP_WEBUI", raising=False)
    monkeypatch.setattr(webui_auth, "assert_safe_startup", lambda host: None)
    import uvicorn

    def _boom(*a, **k):
        raise RuntimeError("port already bound")

    monkeypatch.setattr(uvicorn, "Config", _boom)
    assert app_mod._start_webui() is None  # logged, not raised


def test_stop_webui_none_is_noop():
    app_mod._stop_webui(None)  # must not raise


# ---- HF Space publish prep (user-gated publish; artifacts pinned here) -----
#
# `reachy_mini.apps.assistant.check` (the gate `assistant.publish` runs) is
# strict about naming and store-front files. We can't run the full check
# offline (it pip-installs into a throwaway venv), so pin its STATIC
# requirements here — if any of these regress, the one-click publish breaks.

def test_publish_check_naming_contract():
    """check() derives: entrypoint name == project name; module == <pkg>.main;
    class == CamelCase(<pkg>) — and greps main.py for the literal class def."""
    import tomllib

    data = tomllib.loads((_REPO_ROOT / "pyproject.toml").read_text())
    project_name = data["project"]["name"]
    eps = data["project"]["entry-points"]["reachy_mini_apps"]
    pkg = project_name.replace("-", "_")
    expected_class = "".join(w.capitalize() for w in pkg.split("_"))
    assert eps[project_name] == f"{pkg}.main:{expected_class}"
    main_src = (_REPO_ROOT / pkg / "main.py").read_text()
    assert f"class {expected_class}(ReachyMiniApp)" in main_src


def test_publish_check_storefront_files_exist():
    assert (_REPO_ROOT / "index.html").exists()
    assert (_REPO_ROOT / "style.css").exists()


def test_publish_check_readme_front_matter():
    """README.md needs HF Space YAML front-matter with a title and the
    `reachy_mini` + `reachy_mini_python_app` tags (same parse as check())."""
    import yaml

    lines = (_REPO_ROOT / "README.md").read_text().splitlines()
    assert lines[0].strip() == "---", "README front-matter missing"
    block: list[str] = []
    for line in lines[1:]:
        if line.strip() == "---":
            break
        block.append(line)
    meta = yaml.safe_load("\n".join(block))
    assert meta["title"]
    assert "reachy_mini" in meta["tags"]
    assert "reachy_mini_python_app" in meta["tags"]


def test_boot_trigger_unit_prepared_but_targets_the_daemon_api():
    """The optional cutover oneshot (repo copy only — NOT installed) must POST
    the daemon's start-app route for OUR entry-point name; the standalone
    units must not reference it."""
    unit = (_REPO_ROOT / "systemd" /
            "reachy-subconscious-daemon-app-boot.service").read_text()
    assert "Type=oneshot" in unit
    assert ("/api/apps/start-app/reachy_subconscious_expression_app"
            in unit)
    assert "reachy-mini-daemon.service" in unit


def test_framework_is_never_entered_when_motor_lock_is_held(monkeypatch):
    from reachy_subconscious_expression_app.core.motor_lock import MotorLockHeld

    app, calls = _quiet_app(monkeypatch, _FakeShell)
    app._motor_lock_thread = None

    def held(name, *, expected_app):
        assert expected_app == "reachy_subconscious_expression_app"
        raise MotorLockHeld("standalone guardian owns motors")

    monkeypatch.setattr(app_mod, "motor_lock", held)
    monkeypatch.setattr(app_mod.ReachyMiniApp, "wrapped_run", lambda *a, **kw: calls.append("sdk"))
    with pytest.raises(MotorLockHeld, match="standalone guardian"):
        app.wrapped_run()
    assert calls == ["env"]


def test_sdk_handle_lifetime_is_inside_shared_motor_lock(monkeypatch):
    from contextlib import contextmanager

    app, calls = _quiet_app(monkeypatch, _FakeShell)
    app._motor_lock_thread = None
    injected = object()

    @contextmanager
    def motor_lock(name, *, expected_app):
        assert expected_app == "reachy_subconscious_expression_app"
        calls.append("lock")
        yield
        calls.append("release")

    def sdk(self):
        calls.append("sdk-enter")
        self.run(injected, threading.Event())
        calls.append("sdk-exit")

    monkeypatch.setattr(app_mod, "motor_lock", motor_lock)
    monkeypatch.setattr(app_mod.ReachyMiniApp, "wrapped_run", sdk)
    app.wrapped_run()
    assert _FakeShell.last.served_reachy is injected
    assert calls == ["env", "lock", "sdk-enter", "unmute", "webui-start",
                     "webui-stop", "sdk-exit", "release"]
    assert app._motor_lock_thread is None


def test_direct_run_from_a_different_thread_refuses_before_audio_or_webui(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from reachy_subconscious_expression_app.core.motor_lock import MotorLockHeld

    app, calls = _quiet_app(monkeypatch, _FakeShell)
    with ThreadPoolExecutor(max_workers=1) as pool:
        request = pool.submit(app.run, object(), threading.Event())
        with pytest.raises(MotorLockHeld, match="wrapped motor lock"):
            request.result()
    assert calls == []

@pytest.mark.parametrize("slot_holder, standalone_holds_lock", [
    (None, False),
    ("another_app", False),
    ("reachy_subconscious_expression_app", True),
    ("reachy_subconscious_expression_app", False),
])
def test_sdk_wrapped_start_checks_both_owners(
    monkeypatch, tmp_path, slot_holder, standalone_holds_lock,
):
    """Run the real SDK wrapper with an inert connection and the real app lock."""
    import json
    from contextlib import nullcontext
    from io import BytesIO

    from reachy_mini.apps import app as sdk_app

    from reachy_subconscious_expression_app.core import motor_lock

    lock_path = tmp_path / "motor.lock"
    monkeypatch.setattr(motor_lock, "LOCK_FILE", lock_path)
    monkeypatch.setattr(motor_lock, "HEARTBEAT_FILE", tmp_path / "heartbeat.json")
    monkeypatch.setattr(sdk_app.ReachyMiniApp, "_check_daemon_on_localhost", lambda _: True)

    payload = {"state": "free"}
    if slot_holder:
        payload = {"state": "local_app", "holder_name": slot_holder}

    def daemon_status(url, *, timeout):
        assert url == motor_lock.DAEMON_LOCK_URL
        return BytesIO(json.dumps(payload).encode())

    monkeypatch.setattr("urllib.request.urlopen", daemon_status)
    app, calls = _quiet_app(monkeypatch, _FakeShell)
    app._motor_lock_thread = None
    injected = object()

    class FakeReachy:
        def __init__(self, *, media_backend, connection_mode):
            assert connection_mode == "localhost_only"
            calls.append("sdk-open")

        def __enter__(self):
            return injected

        def __exit__(self, *exc):
            with pytest.raises(motor_lock.MotorLockHeld):
                with motor_lock._FileLock(lock_path):
                    pytest.fail("the app lock must cover SDK teardown")
            calls.append("sdk-close")

    monkeypatch.setattr(sdk_app, "ReachyMini", FakeReachy)
    standalone_lock = motor_lock._FileLock(lock_path) if standalone_holds_lock else nullcontext()
    with standalone_lock:
        if slot_holder != "reachy_subconscious_expression_app" or standalone_holds_lock:
            with pytest.raises(motor_lock.MotorLockHeld):
                app.wrapped_run()
            assert calls == ["env"]
            return

        try:
            app.wrapped_run()
        finally:
            app.stop_event.set()
        assert _FakeShell.last.served_reachy is injected
        assert calls == ["env", "sdk-open", "unmute", "webui-start", "webui-stop", "sdk-close"]
        assert app._motor_lock_thread is None
