"""Test-wide defaults.

The WebUI has a few env-gated security middlewares (M49.8 rate-limit
and M49.9 CORS + Content-Type enforcement) that default to a
production-safe mode. That would break the 800+ tests which fire
hundreds of requests at the in-process TestClient, so we flip them to
"off" / "empty" here, in the project-root conftest, so every test
gets the same baseline. Individual test files that want to exercise
enforcement opt in by monkeypatching the env vars.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

# Belt-and-braces for `from tests.*` imports: some pytest invocations (cwd
# outside the repo, empty PYTHONPATH, absolute test paths) never put the
# project root on sys.path. pyproject `pythonpath = ["."]` is the primary
# fix; this keeps conftest itself and early imports reliable.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


@pytest.fixture(autouse=True)
def _disable_security_middleware_by_default(monkeypatch):
    """Default the security knobs to "off" for every test.

    Why autouse and not session-level: the rate-limit + CORS modules
    re-read env on each request, so any test that bumps these env vars
    inside its body would leak into the next test if we set them once
    at session start. Per-test monkeypatch gives clean isolation.

    Tests that want enforcement opt in by re-monkeypatching, e.g.:

        def test_429(monkeypatch):
            monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "enforce")
            ...
    """
    monkeypatch.setenv("REACHY_RATE_LIMIT_MODE", "off")
    monkeypatch.setenv("REACHY_CORS_ORIGINS", "")
    # restore_full is night-capped (#123). Default tests to daytime so a
    # CI run after 22:00 does not suddenly expect 20% instead of 100%.
    # Night-volume tests delete this env in their own isolate fixture.
    monkeypatch.setenv("REACHY_NIGHT_VOLUME_ENABLED", "0")


@pytest.fixture(autouse=True)
def _isolate_conv_activity(monkeypatch, tmp_path):
    """Redirect the conversation-activity heartbeat into the test tmp dir.

    ``conv_activity.CONV_ACTIVITY_FILE`` is bound at import to
    ``/tmp/reachy-conv-activity.ts``. A leftover stamp (age < 15 s) makes
    ``_turn_blocks_sleep`` true and flakes
    ``test_person_in_view_keeps_300s_timer`` depending on test order.
    """
    from reachy_subconscious_expression_app.conscious import conv_activity as ca

    path = tmp_path / "conv-activity.ts"
    monkeypatch.setenv("REACHY_CONV_ACTIVITY_FILE", str(path))
    monkeypatch.setattr(ca, "CONV_ACTIVITY_FILE", path)


@pytest.fixture(autouse=True)
def _isolate_announce_marker(monkeypatch, tmp_path):
    """Redirect the activity announce marker into the test's tmp dir.

    Writers (guardian track, motion executor, WebUI control routes) resolve
    ``REACHY_ANNOUNCE_MARKER_FILE`` at call time and default to the live
    ``/tmp/announce/last.ts`` contract. Without this, any test that triggers
    ``write_announce_marker`` would clobber the robot's activity chip and
    leak state across tests. Tests that need a specific path still override
    the env var (or pass ``path=``) in their own body.
    """
    monkeypatch.setenv(
        "REACHY_ANNOUNCE_MARKER_FILE", str(tmp_path / "announce-last.ts")
    )


@pytest.fixture(autouse=True)
def _legacy_cloud_scope_for_unrelated_tests(monkeypatch):
    """Keep the existing suite on today's cloud mix unless a test isolates it.

    Production default is ``lan``. Tests that pin the deploy default delete
    ``REACHY_PROCESSING_SCOPE`` and use a temp user-settings file.
    A saved ``processing_scope`` in user-settings still wins.
    """
    monkeypatch.setenv("REACHY_PROCESSING_SCOPE", "cloud")


_REAL_STATE_DIR = (
    Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    / "reachy"
)


@pytest.fixture(autouse=True)
def _isolate_persistent_state_paths(monkeypatch, tmp_path):
    """Issue #64/#67 — no test may read or write the operator's real
    ``~/.local/state/reachy``.

    Many modules bind ``persistent_path(...)`` constants at IMPORT time
    (``listening.LISTENING_FILE``, ``active_mode``, ...), so an env var set now
    cannot redirect them. Walk the loaded app modules and re-point every module
    level ``Path`` that lives under the real state dir into this test's tmp
    dir. (A robot-side test run that toggled ``listening`` once left the live
    wake word disarmed for days.) Also sets ``XDG_STATE_HOME`` so anything
    resolved lazily is redirected too.
    """
    import sys
    st = tmp_path / "xdg-state"
    monkeypatch.setenv("XDG_STATE_HOME", str(st))
    monkeypatch.setenv("REACHY_USER_SETTINGS_FILE", str(tmp_path / "user-settings.json"))
    real = str(_REAL_STATE_DIR)
    for name, mod in list(sys.modules.items()):
        if not name.startswith("reachy_subconscious_expression_app") or mod is None:
            continue
        try:
            items = list(vars(mod).items())
        except Exception:
            continue
        for attr, val in items:
            if isinstance(val, Path) and str(val).startswith(real):
                monkeypatch.setattr(mod, attr, st / "reachy" / val.name, raising=False)


@pytest.fixture(autouse=True)
def _isolate_persona_listeners(monkeypatch):
    """Guardians created by other tests must not resynthesize wake audio."""
    from reachy_subconscious_expression_app.identity import personas

    monkeypatch.setattr(personas, "_persona_change_listeners", [])


@pytest.fixture(autouse=True)
def _isolate_tts_voice_file(monkeypatch, tmp_path):
    """Redirect announcement voice + engine files so tests never write
    the operator's real ``~/.local/state/reachy/tts-voice.txt`` /
    ``tts-engine.txt``.

    Both paths are bound at import; monkeypatch the module attrs.
    Issue #11 upgrade/downgrade calls ``set_selection`` and would otherwise
    flip the live robot's TTS engine.
    """
    try:
        from reachy_subconscious_expression_app.tts import engines as tts_engines
        monkeypatch.setattr(
            tts_engines, "VOICE_CONFIG_FILE", tmp_path / "tts-voice.txt",
        )
        monkeypatch.setattr(
            tts_engines, "ENGINE_CONFIG_FILE", tmp_path / "tts-engine.txt",
        )
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_chat_gate(monkeypatch, tmp_path):
    """Redirect the host-only chat gate so tests never write the live file
    and /wake conversation=true stays default ON."""
    try:
        from reachy_subconscious_expression_app.webui import chat_gate
        monkeypatch.setattr(chat_gate, "CHAT_FILE", tmp_path / "chat-enabled")
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _isolate_live_contract_files(monkeypatch, tmp_path):
    """Redirect every ``live_contracts`` tmpfs path into the test's tmp dir.

    These contracts (guardian-state, transcript, conv-backend, conv pidfile,
    guardian-request) resolve their location from an env var at call time and
    default to a *real* ``/tmp/reachy-*`` path shared with the running robot.
    Tests that construct a ``Guardian`` and call ``wake()``/``sleep()`` invoke
    ``write_guardian_state`` — which, without this fixture, clobbers the live
    robot's guardian-state file (observed 2026-05-29: a test run left the
    Overview/Signals badge stuck reading "LISTENING" while the real guardian
    was asleep). Redirecting per-test keeps the suite hermetic and the live
    robot's contracts untouched. Tests needing a specific path still override
    the relevant env var inside their own body.
    """
    monkeypatch.setenv("REACHY_GUARDIAN_STATE_FILE", str(tmp_path / "guardian-state.json"))
    monkeypatch.setenv("REACHY_ROVER_CHARGE_STATUS_FILE", str(tmp_path / "rover-charge.json"))
    monkeypatch.delenv("UGV_ESP32_CHARGE_MONITOR", raising=False)
    monkeypatch.setenv("REACHY_TRANSCRIPT_FILE", str(tmp_path / "transcript.jsonl"))
    monkeypatch.setenv("REACHY_CONV_BACKEND_FILE", str(tmp_path / "conv-backend.json"))
    monkeypatch.setenv("REACHY_VOICE_PATH_FILE", str(tmp_path / "voice-path.json"))
    monkeypatch.setenv("REACHY_CONV_PIDFILE", str(tmp_path / "conv.pid"))
    monkeypatch.setenv("REACHY_GUARDIAN_REQUEST_FILE", str(tmp_path / "guardian-request.txt"))
    # M102 — the WebUI guard pan-request contract. Without this, a route or
    # patrol test that writes a pan request would clobber the LIVE robot's
    # /tmp/reachy-guard-pan-request and could nudge a real patrol.
    monkeypatch.setenv("REACHY_GUARD_PAN_REQUEST_FILE", str(tmp_path / "guard-pan-request"))
    # The sticky patrol on/off flag — same hazard: a toggle test must not write
    # the LIVE robot's /tmp/reachy-guard-patrol-enabled and pause a real patrol.
    monkeypatch.setenv("REACHY_GUARD_PATROL_ENABLED_FILE", str(tmp_path / "guard-patrol-enabled"))
    # The sticky head-pitch override — same hazard: a slider/route test must not
    # write the LIVE robot's /tmp/reachy-guard-head-pitch and tilt a real head.
    monkeypatch.setenv("REACHY_GUARD_HEAD_PITCH_FILE", str(tmp_path / "guard-head-pitch"))
    # Camera base-yaw self-calibration is a LIVE-robot-only routine (it commands
    # the base + reads the camera in a tight loop on guard entry). Disable it for
    # the whole suite so driving the patrol loop in tests never does the
    # calibration sweep; the pure gain math is covered by test_base_calibration.
    monkeypatch.setenv("REACHY_GUARD_BASE_CALIBRATE", "0")
    # LLM-backend health: the @health.tracked decorators record an outcome to
    # this file on every LLM call, so ANY test that drives a decorated
    # classify/interpret/batch/expression path (even ones that know nothing of
    # llm.health) would otherwise write the LIVE robot's health file and make
    # the dashboard chip show stale test outcomes. Redirect per-test.
    monkeypatch.setenv("REACHY_LLM_HEALTH_FILE", str(tmp_path / "llm-health.json"))
    # Issue #11 — provider-mode file. Upgrade/downgrade tests write it; prepare_hf
    # reads it. Without this, a leftover saas mode on the live robot would flip
    # HF-force tests, and a test run would clobber the operator's persisted mode.
    monkeypatch.setenv(
        "REACHY_PROVIDER_MODE_FILE", str(tmp_path / "provider-mode.json")
    )
    monkeypatch.setenv("REACHY_LOOK_AT_RESULT_FILE", str(tmp_path / "look-at-result.json"))
    monkeypatch.setenv("REACHY_LOOK_AT_REQUEST_FILE", str(tmp_path / "look-at-request.json"))
    monkeypatch.setenv("REACHY_CAMERA_FRAME_FILE", str(tmp_path / "camera-frame.jpg"))
    monkeypatch.setenv("REACHY_CONV_ALIVE_FILE", str(tmp_path / "conv-alive"))
    # Issue #89 — peek-view metrics (no images). Never write the live tmp file.
    monkeypatch.setenv("REACHY_STATUE_PEEK_VIEW_FILE",
                       str(tmp_path / "statue-peek-view.json"))
    # Issue #54 — sleep()/kill_motors()/the subconscious now always publish
    # motor rest/wake; never clobber the live robot's motor-state contract.
    monkeypatch.setenv("REACHY_MOTOR_STATE_FILE", str(tmp_path / "motor-state.json"))


@pytest.fixture(autouse=True)
def _isolate_wave_to_chat(monkeypatch, tmp_path):
    """Issue #48 — keep wave-to-chat hermetic: its persistent toggle file goes
    to tmp, and the pose estimator can never find the robot's real
    ``yolov8n-pose.pt`` (so a test that runs the guardian loop with a fake
    camera never loads torch/ultralytics). Tests opt in with an injected
    estimator or their own ``REACHY_POSE_WEIGHTS``."""
    from reachy_subconscious_expression_app.behaviours import wave_to_chat
    from reachy_subconscious_expression_app.guard import pose
    monkeypatch.setattr(wave_to_chat, "WAVE_TO_CHAT_FILE", tmp_path / "wave-to-chat")
    monkeypatch.setattr(pose, "_KNOWN_LOCATIONS", ())
    monkeypatch.delenv("REACHY_POSE_WEIGHTS", raising=False)
    monkeypatch.setattr(pose, "_shared", None)
    monkeypatch.setattr(pose, "_wakeword_coexist", False)
    # The wave hello waits for the live chat session in a background thread;
    # under test, check once synchronously so no thread outlives the
    # tmp-path monkeypatches (it must never write the live conv inbox).
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    monkeypatch.setattr(Guardian, "WAVE_HELLO_TIMEOUT_S", 0.0)
    monkeypatch.setattr(Guardian, "CHAT_LIVE_TIMEOUT_S", 0.0)


@pytest.fixture(autouse=True)
def _isolate_recency_file(monkeypatch, tmp_path):
    """Redirect the M66 primitive-recency store into the test's tmp dir.

    ``recency.recency_file()`` resolves ``REACHY_RECENCY_FILE`` on every
    operation and defaults to the REAL ``/tmp/reachy-primitive-recency.json``
    shared with the running robot. The store is written by production paths
    the suite exercises constantly (motion executor stages, drainer picks),
    so without this fixture a test run would smear thousands of synthetic
    "fires" into the live robot's anti-repetition weights — and weights
    would leak between tests. Tests needing a specific path or tunables
    still override the env vars inside their own body.
    """
    monkeypatch.setenv("REACHY_RECENCY_FILE", str(tmp_path / "primitive-recency.json"))


@pytest.fixture(autouse=True)
def _isolate_persona_file(monkeypatch, tmp_path):
    """Redirect the file-backed "current persona" pick into the test's tmp dir.

    ``personas.current_persona_file()`` resolves ``REACHY_CURRENT_PERSONA_FILE``
    on every call, so defaulting it to a tmp path here guarantees no test can
    read or write the operator's real ``~/.config/reachy/current_persona.txt`` —
    even tests that don't set their own override. Before this, the path was a
    module constant frozen at first import: a test that imported ``personas``
    before setting the env var (any cross-file import order, e.g. under shuffled
    runs) wrote the REAL file via ``set_current_persona``/``POST /personas/select``
    and leaked it across tests, flipping ``is_default`` (observed 2026-06-05:
    ``test_personas_current_returns_default_when_no_pick`` failed because a
    sibling test had left a real pick on disk). Tests needing a specific path
    still override the env var inside their own body/fixture.
    """
    monkeypatch.setenv("REACHY_CURRENT_PERSONA_FILE", str(tmp_path / "current_persona.txt"))


@pytest.fixture(autouse=True)
def _isolate_wake_armed_set(monkeypatch, tmp_path):
    """Redirect the M67 file-backed wake-word armed-set into the test's tmp dir.

    ``wakewords.armed_set.armed_file()`` resolves ``REACHY_WAKE_ARMED_FILE``
    on every call, so defaulting it here guarantees no test can read the
    operator's real ``~/.local/state/reachy/wake-armed.json`` — or, far
    worse, WRITE it via ``POST /wake_words/armed`` and live-re-arm the
    RUNNING robot's listener (the guardian polls that file once a second).
    Resolution-at-call-time + per-test env keeps it hermetic regardless of
    import order (the personas-file lesson above). Tests needing a specific
    path still override the env var in their own body.
    """
    monkeypatch.setenv("REACHY_WAKE_ARMED_FILE", str(tmp_path / "wake-armed.json"))


@pytest.fixture(autouse=True)
def _isolate_wake_mode_map(monkeypatch, tmp_path):
    """Redirect the M64 file-backed wakeword→mode map into the test's tmp dir.

    Same rationale as ``_isolate_wake_armed_set`` above:
    ``wakewords.mode_map.mode_file()`` resolves ``REACHY_WAKE_MODE_FILE`` on
    every call, so defaulting it here keeps tests from reading the
    operator's real ``~/.local/state/reachy/wake-modes.json`` — or WRITING
    it via ``POST /wake_words/mode``, which the LIVE guardian consults on
    the very next wake event (no poll; per-event read)."""
    monkeypatch.setenv("REACHY_WAKE_MODE_FILE", str(tmp_path / "wake-modes.json"))


@pytest.fixture(autouse=True)
def _isolate_voice_profiles_file(monkeypatch, tmp_path):
    """Redirect the voice-profiles JSON store into the test's tmp dir (issue #181).

    Without this, a resolver call could read or write the operator's real
    voice-profiles.json in the state dir.
    """
    monkeypatch.setenv("REACHY_VOICE_PROFILES_FILE", str(tmp_path / "voice-profiles.json"))


@pytest.fixture(autouse=True)
def _isolate_mood_state(monkeypatch, tmp_path):
    """Redirect the module-level mood singleton into the test's tmp dir.

    ``mood_state.record_event()`` is wired into production paths the suite
    exercises constantly — guardian ``wake()``/``sleep()``, the transcript
    tap, the notification drainer, the conv agent tool. The singleton's
    default ``MoodState`` persists to a REAL file under ``Path.home()``, so
    without this fixture every such test would mutate the operator's live
    mood file (and tests would smear mood deltas into each other). A fresh
    per-test instance keeps the suite hermetic; tests that want a specific
    state still construct their own ``MoodState(state_path=...)``."""
    from reachy_subconscious_expression_app.expression import mood_state as ms
    monkeypatch.setattr(
        ms, "_DEFAULT", ms.MoodState(state_path=tmp_path / "mood_state.json")
    )


@pytest.fixture(autouse=True)
def _noop_volume_controller_by_default(request, monkeypatch):
    """Keep guardian sleep()/wake() tests from shelling out to real ALSA amixer (M90).

    The Guardian builds a default ``VolumeController`` whose ``fade_to_silence``
    spawns a ~10 s daemon thread that calls ``amixer``. In a test that means real
    subprocess calls that mutate the HOST volume AND a leaked background thread
    whose timing flakes other tests (observed 2026-06-04:
    ``test_inactivity_loop_defers_sleep_while_chat_active`` failed in-suite but
    passed in isolation). Patch the symbol the orchestrator constructs so the
    default is inert; tests that actually exercise volume inject their own fake
    via the ``volume=`` ctor arg (that injection still wins over this default).

    A test that genuinely needs the REAL ``VolumeController`` as the Guardian
    default (e.g. asserting the ctor builds one) opts out with
    ``@pytest.mark.real_volume`` — it stays hermetic by simply not calling any
    fade/sleep path that would shell out.
    """
    if request.node.get_closest_marker("real_volume") is not None:
        return

    class _NoOpVolume:
        def set_percent(self, p):  # noqa: D401
            return True

        def current_percent(self):
            return None

        def fade(self, *a, **k):
            return None

        def fade_to_silence(self, *a, **k):
            return None

        def restore_full(self):
            return True

    monkeypatch.setattr(
        "reachy_subconscious_expression_app.guardian.orchestrator.VolumeController",
        _NoOpVolume,
        raising=True,
    )


@pytest.fixture(autouse=True)
def _isolate_credentials_env_file(monkeypatch, tmp_path):
    """Redirect the M16 credentials ``.env`` default away from the operator's
    real ``~/reachy-boot/.env`` (M93).

    Two reasons: (a) tests must never read the live secrets file, and
    (b) M93 made the network TTS engine re-read this file at *speak time*
    (``tts.engines.resolve_network_env``), so an operator-configured
    ``REACHY_TTS_NETWORK_*`` entry on the host would flip engine
    availability under any test that only manipulates ``os.environ``
    (e.g. the M28 ``is_available`` cases). The default points at a
    nonexistent per-test file, so the resolver and ``list_credentials``
    fall straight through to the process-env tier — exactly the pre-M93
    semantics. Tests that exercise the file tier monkeypatch
    ``credentials.DEFAULT_ENV_FILE`` to their own tmp path (the
    established ``test_credentials.py`` / ``test_daemon_app.py`` pattern).
    """
    from reachy_subconscious_expression_app.core import credentials
    monkeypatch.setattr(credentials, "DEFAULT_ENV_FILE", tmp_path / "boot.env")


@pytest.fixture(autouse=True)
def _onboard_stt_unavailable_by_default(monkeypatch):
    """On-board STT (faster-whisper) is installed on the robot: never load the
    real model in tests. Default to an instance that reports unavailable, so
    LOCAL_STT_MODE=auto prefers the (mocked) remote path and only falls
    through to on-board when remote is empty or fails; on-board tests inject
    their own fake loader."""
    from reachy_subconscious_expression_app.conversation import onboard_stt

    def _no_model(*_a, **_k):
        raise RuntimeError("on-board STT disabled in tests")

    monkeypatch.setattr(onboard_stt, "_shared",
                        onboard_stt.OnboardWhisper("test", loader=_no_model))
    monkeypatch.delenv(onboard_stt.MODE_ENV, raising=False)


@pytest.fixture(autouse=True)
def _fake_conv_console(monkeypatch):
    """``ConvManager.run()`` swaps conv's ``LocalStream.record_loop`` for the
    threaded mic reader. Give run() tests a throwaway console module so they
    neither need the vendor package nor mutate the real class."""
    import types
    from reachy_subconscious_expression_app.conscious.conv_manager import ConvManager

    async def _record_loop(self):  # pragma: no cover - identity only
        return None

    console = types.SimpleNamespace(
        LocalStream=type("LocalStream", (), {"record_loop": _record_loop}))
    monkeypatch.setattr(ConvManager, "_load_console", lambda self: console)


@pytest.fixture(autouse=True)
def _isolate_conv_inject_and_pre_prompt_files(monkeypatch, tmp_path):
    """Redirect the conv-inject inbox, conv-alive heartbeat and M21.5
    pre-prompt store into the test's tmp dir (M20 reader close-out).

    Three reasons this must be suite-wide and not per-test:

    * the M20 ``ConvInjectReader`` (started by every ``ConvManager.run()``)
      resolves ``completion_handler.CONV_INJECT_FILE`` / ``CONV_ALIVE_FILE``
      lazily at poll time — without this fixture a run() test would tail the
      REAL persistent inbox and stamp the LIVE robot's conv-alive heartbeat
      (which reroutes agent completions and suppresses the ambient-noise
      sampler on the running robot);
    * the M21.5 splice in ``conv_prompt`` calls ``consume_pre_prompt()``,
      which atomically CLEARS the store — without this fixture any test that
      invokes the wrapped ``get_session_instructions`` would consume (and
      destroy) the live robot's pending silent notifications; and
    * hermeticity: the live conv app's real heartbeat/inbox content must not
      leak into assertions (the established live-contracts lesson above).

    Tests needing specific paths still monkeypatch the same attributes in
    their own body (the established ``test_agents.py`` pattern).
    """
    from reachy_subconscious_expression_app.agents import completion_handler as ch
    import reachy_subconscious_expression_app.notifications as notif
    from reachy_subconscious_expression_app.notifications import silent as notif_silent

    monkeypatch.setattr(ch, "CONV_INJECT_FILE", tmp_path / "conv-inject.jsonl")
    monkeypatch.setattr(ch, "CONV_ALIVE_FILE", tmp_path / "conv-alive")
    pre_prompt = tmp_path / "pending-notifications.jsonl"
    monkeypatch.setattr(notif, "PRE_PROMPT_FILE", pre_prompt)
    monkeypatch.setattr(notif_silent, "PRE_PROMPT_FILE", pre_prompt)


@pytest.fixture(autouse=True)
def _isolate_slack_integration(monkeypatch, tmp_path):
    """M95 — keep every test off the operator's live Slack config + secrets.

    Two surfaces to isolate:

      * The plain file-backed config (``channel_id`` / ``public_base_url`` /
        ``enabled``). ``slack.CONFIG_FILE`` is resolved *at import time* via
        ``persistent_path("REACHY_SLACK_CONFIG_FILE", "slack-config.json")``,
        so setting the env var per-test is too late — we monkeypatch the
        already-resolved module attribute to a per-test tmp path (and set the
        env var too, for any code that re-resolves). Without this a config
        roundtrip test would clobber the running robot's slack-config.json.

      * The ``SLACK_*`` env/credentials. The bot/app tokens and the env-tier
        config overrides (``SLACK_CHANNEL_ID`` / ``SLACK_PUBLIC_BASE_URL`` /
        ``SLACK_ENABLED``) are cleared from ``os.environ`` so a host that has
        the operator's real values exported can't flip ``is_configured`` /
        ``is_enabled`` under a test that only touches the file tier. The
        secrets ``.env`` itself is already redirected by
        ``_isolate_credentials_env_file`` above (same ``DEFAULT_ENV_FILE``),
        so a clean process-env here means tokens read as unset by default.

    Tests that want specific values set them explicitly (env, the config file
    via ``slack.set_config``, or the credentials path).
    """
    from reachy_subconscious_expression_app.integrations import slack

    cfg = tmp_path / "slack-config.json"
    monkeypatch.setenv("REACHY_SLACK_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(slack, "CONFIG_FILE", cfg)

    for var in (
        "SLACK_BOT_TOKEN", "SLACK_APP_TOKEN",
        "SLACK_CHANNEL_ID", "SLACK_PUBLIC_BASE_URL", "SLACK_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _isolate_ftp_integration(monkeypatch, tmp_path):
    """M96 — keep every test off the operator's live FTP config + FTP_PASSWORD.

    Same shape as ``_isolate_slack_integration``: redirect the import-time
    ``ftp.CONFIG_FILE`` to a per-test tmp path (and set the env for re-resolvers)
    and clear the ``FTP_*`` env so a host that has real values exported can't
    flip ``is_configured`` / ``is_enabled`` under a test that only sets the file
    tier. The secret ``FTP_PASSWORD`` is cleared too; the ``.env`` is already
    redirected by ``_isolate_credentials_env_file``."""
    from reachy_subconscious_expression_app.integrations import ftp

    cfg = tmp_path / "ftp-config.json"
    monkeypatch.setenv("REACHY_FTP_CONFIG_FILE", str(cfg))
    monkeypatch.setattr(ftp, "CONFIG_FILE", cfg)

    for var in (
        "FTP_PASSWORD", "FTP_HOST", "FTP_PORT", "FTP_USER",
        "FTP_REMOTE_DIR", "FTP_TLS", "FTP_ENABLED",
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture(autouse=True)
def _reset_feature_budget():
    """Wakeword XOR vision token must not leak across tests.

    Guardian sleep/wake now acquire the exclusive RAM stack. A leftover
    ``WAKEWORD`` holder would make a later vision test skip YOLO.
    """
    from reachy_subconscious_expression_app.core import feature_budget

    feature_budget.reset()
    yield
    feature_budget.reset()


@pytest.fixture(autouse=True)
def _isolate_sleep_lock_and_amp(monkeypatch, tmp_path):
    """Sleep lock + speaker-amp (docs/SLEEP_LOCK.md) hermeticity.

    * The lock file resolves to the XDG state dir by default — a test calling
      ``Guardian.sleep()`` must never lock the LIVE robot (nor be blocked by a
      live lock). Redirect it per-test.
    * The behaviour is default-ON in production; most of the suite predates it
      and does sleep → wake-word → wake round-trips, so it is OFF here. The
      sleep-lock tests opt back in (``monkeypatch.delenv``/``setenv``).
    * The amp control (``PCM,1``) is disabled so no test shells out to amixer
      on a real card; amp tests inject a fake runner and re-enable it.
    """
    monkeypatch.setenv("REACHY_SLEEP_LOCK_FILE", str(tmp_path / "sleep-lock"))
    monkeypatch.setenv("REACHY_SLEEP_LOCK", "off")
    # Persisted e-stop latch: a test calling kill_motors must never latch the
    # LIVE robot (nor boot into a stale latch). Same XDG dir as the lock.
    monkeypatch.setenv("REACHY_ESTOP_LATCH_FILE", str(tmp_path / "motor-estop"))
    # Never ask a real daemon for its motor mode (localhost:8000) from tests.
    monkeypatch.setenv("REACHY_DAEMON_MOTORS_URL", "off")
    monkeypatch.setenv("REACHY_AMP_CONTROL", "none")
    monkeypatch.setenv("REACHY_AMP_PRE_SLEEP_FILE", str(tmp_path / "amp-pre-sleep"))


# ---- issue #78: off-robot skip markers ---------------------------------------
#
# hardware / needs_models / needs_clips are registered in pyproject.toml.
# Tests that need the robot venv, wake-word weights, or recorded clips are
# marked (see pytest_collection_modifyitems) and skipped here when the
# dependency is missing, so an off-robot run reports only real failures.

_SAFETY_LOOP_TESTS = frozenset({
    "test_estop_clears_queue_and_disables_motors_no_animation",
    "test_autosleep_fires_after_idle_and_writes_state",
})

_INSTRUCTOR_TESTS = frozenset({
    "test_analysis_client_local_md_json",
    "test_analysis_client_cloud_tools",
    "test_analysis_client_cloud_no_token_raises",
    "test_summarise_batch_with_llm_returns_summary_when_instructor_succeeds",
    "test_summarise_batch_with_llm_returns_none_on_exception",
    "test_classify_returns_none_without_hf_token",
    "test_classify_success_prefixes_title_and_uses_default_model",
    "test_classify_without_title_sends_bare_message",
    "test_classify_backfills_mood_category_from_intent",
    "test_classify_honours_explicit_model_override",
    "test_classify_returns_none_on_llm_exception",
    "test_summarise_batch_empty_list_returns_none",
    "test_summarise_batch_skips_entries_with_invalid_request",
    "test_summarise_batch_all_invalid_returns_none_without_llm_call",
    "test_interpret_returns_none_without_hf_token",
    "test_interpret_success_uses_classified_fields_and_strips_text",
    "test_interpret_placeholders_when_classified_is_none",
    "test_interpret_falls_back_to_req_urgency_when_classified_none",
    "test_interpret_returns_none_on_llm_exception",
    "test_instructor_llm_forces_source_to_ambient",
    "test_instructor_llm_uses_env_model_override",
    "test_instructor_llm_default_model_is_curated",
    "test_instructor_llm_network_failure_returns_none",
})


def _importable(name: str) -> bool:
    """True only if the package is a real install, not a test stub in sys.modules."""
    import importlib.util
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ModuleNotFoundError, ValueError):
        return False
    if spec is None or spec.origin in (None, "namespace"):
        return False
    return True


# Cached at first use (collection time) so a later test that injects a fake
# ``reachy_mini`` into sys.modules cannot flip hardware skips off.
_SDK_AVAILABLE: bool | None = None
_WAKE_MODELS_AVAILABLE: bool | None = None
_CLIPS_AVAILABLE: bool | None = None


def robot_sdk_available() -> bool:
    global _SDK_AVAILABLE
    if _SDK_AVAILABLE is None:
        _SDK_AVAILABLE = any(_importable(n) for n in (
            "reachy_mini",
            "reachy_mini_conversation_app",
            "reachy_mini_dances_library",
        ))
    return _SDK_AVAILABLE


def wake_models_available() -> bool:
    global _WAKE_MODELS_AVAILABLE
    if _WAKE_MODELS_AVAILABLE is None:
        from reachy_subconscious_expression_app.wakewords.registry import MODELS_DIR
        _WAKE_MODELS_AVAILABLE = (
            MODELS_DIR.is_dir() and any(MODELS_DIR.glob("*.tflite"))
        )
    return _WAKE_MODELS_AVAILABLE


def clips_available() -> bool:
    global _CLIPS_AVAILABLE
    if _CLIPS_AVAILABLE is None:
        if robot_sdk_available():
            _CLIPS_AVAILABLE = True
        else:
            try:
                from reachy_subconscious_expression_app.expression.primitives import (
                    _load_emotions_from_hf_cache,
                )
                _CLIPS_AVAILABLE = bool(_load_emotions_from_hf_cache())
            except Exception:
                _CLIPS_AVAILABLE = False
    return _CLIPS_AVAILABLE


def robot_meshes_available() -> bool:
    meshes = (
        Path(__file__).resolve().parent.parent
        / "reachy_subconscious_expression_app" / "webui" / "static"
        / "robot-3d" / "meshes"
    )
    if not meshes.is_dir():
        return False
    return sum(1 for _ in meshes.glob("*.stl")) + sum(1 for _ in meshes.glob("*.STL")) >= 5


def pytest_collection_modifyitems(config, items):
    """Auto-mark tests that cannot pass off-robot.

    The two safety-loop tests in test_subconscious_loop_gaps.py are left
    unmarked on purpose (issue #78): they must stay visible failures.
    """
    hardware_files = (
        "test_daemon_app.py",
        "test_folded_app.py",
        "test_huggingface_realtime_token.py",
        "test_skill_tools.py",
        "test_ha_tools.py",
        "test_desire_tools.py",
    )
    hardware_names = (
        "test_install_adds_core_and_secondary_tools",
        "test_guardian_wave_turns_body_before_greeting",
        "test_run_self_owned_takes_lock_and_opens_handle",
        "test_run_injected_skips_lock_and_uses_shared_handle",
        "test_run_comes_up_motor_paused_skips_energize",
        "test_run_not_paused_energizes_normally",
        "test_run_survives_watchdog_start_failure",
        "test_run_shutdown_does_not_disengage_while_paused",
        "test_run_rereads_motor_pause_per_desire",
        "test_run_flags_motor_busy_around_real_motor_write",
        "test_run_clears_motor_busy_even_when_execute_raises",
        "test_run_downgrades_to_tts_only_when_guard_engages_in_read_set_gap",
        "test_run_holds_express_motion_until_guard_releases",
        "test_recorded_moves_imports_after_shim",
        "test_autosleep_announces_in_persona_voice",
        "test_desire_after_rest_reenergizes_motors",
        "test_executor_records_played_stage",
        "test_executor_threads_explicit_instructions",
        "test_executor_derives_from_prosody_when_unset",
        "test_execute_desire_waits_then_plays",
        "test_execute_desire_tts_only_path_also_waits",
        "test_nudge_pose_body_yaw_carries_world_look",
        "test_sample_real_dance_if_library_present",
        "test_default_registry_loads_real_libraries",
        "test_registry_pick_for_mood_chooses_a_known_primitive",
        "test_registry_by_category_returns_only_tagged_primitives",
        "test_tags_cover_all_known_dances",
        "test_tags_cover_most_known_emotions",
    )
    models_files = (
        "test_wakewords.py",
        "test_wake_armed_set.py",
        "test_wake_mode_map.py",
    )
    models_names = (
        "test_guardian_default_wake_models_arms_personas_plus_guard_action",
        "test_guardian_env_override_single_model",
        "test_guardian_env_override_csv_pair",
        "test_guard_word_armed_by_default",
        "test_wakeword_env_source",
        "test_wakeword_file_source_beats_env",
        "test_wake_armed_payload_includes_route_labels",
    )
    clips_names = (
        "test_intro_primitive_varies_by_source",
        "test_intro_primitive_unknown_source_falls_back_to_attentive1",
        "test_intro_pool_mode_fixed_uses_thoughtful1",
        "test_intro_pool_mode_random_pool_picks_from_union",
        "test_content_desire_uses_pool_for_mood_celebrate",
        "test_content_desire_uses_pool_for_mood_alert_fearful",
        "test_content_desire_falls_back_when_mood_missing",
        "test_batch_summary_content_gesture_by_dominant_urgency",
        "test_m2013_celebrate_yields_three_stage_sequence",
        "test_m2013_alert_fearful_yields_three_stage_sequence",
        "test_m2013_inform_curious_yields_three_stage_sequence",
        "test_m2013_opener_matches_intro_attention_pool_for_source",
        "test_m2013_critical_urgency_uses_strict_closer",
        "test_m2013_anim_off_env_falls_back_to_single_primitive",
        "test_m2013_max_stages_1_equivalent_to_disabled",
        "test_m2013_max_stages_2_drops_closer",
        "test_m2013_executor_early_stops_when_tts_finishes_mid_sequence",
        "test_m2013_executor_closer_holds_when_tts_outlasts_sequence",
        "test_m2013_executor_single_stage_preserves_legacy_aplay_path",
        "test_expression_on_by_default_keeps_gesture",
        "test_express_lists_live_catalog_not_hardcoded_only",
        "test_express_degraded_when_catalog_empty",
        "test_primitives_catalog_counts_match_registry",
        "test_at_least_5_meshes_present_on_disk",
    )

    for item in items:
        if item.name in _SAFETY_LOOP_TESTS:
            continue
        path = Path(str(item.fspath)).name
        orig = item.originalname if hasattr(item, "originalname") else item.name
        if path in hardware_files or orig in hardware_names or item.name in hardware_names:
            item.add_marker(pytest.mark.hardware)
        if path in models_files or orig in models_names or item.name in models_names:
            item.add_marker(pytest.mark.needs_models)
        if orig in clips_names or item.name in clips_names or orig.startswith("test_m2013_"):
            item.add_marker(pytest.mark.needs_clips)


def pytest_runtest_setup(item):
    if item.name in _SAFETY_LOOP_TESTS:
        return
    if item.get_closest_marker("hardware") and not robot_sdk_available():
        pytest.skip("robot SDK not installed")
    if item.get_closest_marker("needs_models") and not wake_models_available():
        pytest.skip("wake-word / vision model files not installed")
    if item.get_closest_marker("needs_clips"):
        if item.name == "test_at_least_5_meshes_present_on_disk":
            if not robot_meshes_available():
                pytest.skip("robot STL meshes not installed")
        elif not clips_available():
            pytest.skip("recorded motion clips not installed")

    orig = getattr(item, "originalname", item.name)
    path = Path(str(item.fspath)).name
    # Robot-venv extras: skip cleanly rather than ERROR/FAIL on ImportError.
    if path in ("test_notifications_mqtt.py",) or orig in (
        "test_default_queue_picks_mqtt_when_host_set_and_connect_succeeds",
        "test_default_queue_falls_back_to_jsonl_when_mqtt_connect_fails",
    ):
        if not _importable("paho.mqtt.client"):
            pytest.skip("paho-mqtt not installed")
    if path in ("test_entity_search.py", "test_conv_guide_tool.py"):
        if not _importable("haystack"):
            pytest.skip("haystack not installed")
    if orig in _INSTRUCTOR_TESTS or item.name in _INSTRUCTOR_TESTS:
        if not _importable("instructor"):
            pytest.skip("instructor not installed")
    if orig in (
        "test_get_engine_default_is_piper_or_fallback",
        "test_unknown_engine_falls_back_to_default",
    ):
        # Default engine is piper; off-robot only espeak is typically present.
        from reachy_subconscious_expression_app.tts import engines as tts
        name, eng = tts.get_engine()
        if not eng.is_available():
            pytest.skip(f"default TTS engine {name!r} is not available")
    if orig.startswith("test_assemble_animation_") or orig in (
        "test_on_event_utterance_is_text_only_no_gallery_gif",
        "test_on_event_falls_back_to_text_when_upload_fails",
    ):
        if not _importable("PIL"):
            pytest.skip("Pillow not installed")
    if orig in (
        "test_pipeline_and_engine_agree",
        "test_change_voice_normalises_model",
    ):
        if not _importable("fastrtc"):
            pytest.skip("fastrtc not installed")


@pytest.fixture(autouse=True)
def _no_boot_import_warmup(monkeypatch):
    """#201: Guardian.run() warms heavy imports (torch, the conv app) on a
    background thread. Unit tests must not import those for real."""
    try:
        from reachy_subconscious_expression_app.core import warm_imports
    except Exception:
        return
    monkeypatch.setattr(warm_imports, "boot_warmup", lambda *a, **k: None)
