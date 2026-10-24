"""M95 — integrations framework + Slack + Integrations-tab route tests.

Fully offline. EVERY Slack HTTP call is mocked at the ``SlackClient._urlopen``
seam (the single network indirection) or by stubbing the integration's own
client/post methods — no socket ever opens. The autouse ``_isolate_slack_*``
and ``_isolate_credentials_env_file`` conftest fixtures keep the live config
file + secrets out of reach, so these tests neither read nor write anything the
running robot owns.

Coverage map:
  * framework  — registry lists Slack; dispatcher tail-from-EOF + debounce
    (injected clock) + enabled-only fan-out + survives a raising integration.
  * slack      — is_configured/is_enabled logic; config roundtrip + env
    precedence; masked status never leaks the token (secret canary); on_event
    payload = summary + deep link with a mocked upload; GIF assembly N/1/0
    frames; all-failure-swallowed.
  * routes     — page render + testids; status badges per state; enable/config/
    clear roundtrip (tmp-redirected); test-message route (mocked); auth tiers;
    secret never in HTML.
"""

from __future__ import annotations

import io
import json

import pytest
from fastapi.testclient import TestClient

import reachy_subconscious_expression_app.core.credentials as creds
import reachy_subconscious_expression_app.webui.server as server
from reachy_subconscious_expression_app.integrations import dispatcher as disp_mod
from reachy_subconscious_expression_app.integrations import registry, slack
from reachy_subconscious_expression_app.integrations.base import Integration
from reachy_subconscious_expression_app.integrations.dispatcher import (
    IntegrationDispatcher,
)

# A token-shaped string used as the secret canary across every test that must
# prove the value never reaches a status payload / the rendered HTML / a route
# response. Distinctive so a substring search can't false-negative.
CANARY_TOKEN = "xoxb-CANARY-9f3a2b1c-do-not-leak-7777"
CANARY_APP_TOKEN = "xapp-CANARY-1a2b3c4d-do-not-leak-8888"


# ======================================================================
# helpers
# ======================================================================


class _FakeIntegration(Integration):
    """A minimal in-test integration: counts on_event calls, optionally raises."""

    def __init__(self, key, *, enabled=True, configured=True, raises=False):
        self.key = key
        self.display_name = key.title()
        self._enabled = enabled
        self._configured = configured
        self._raises = raises
        self.calls: list[dict] = []

    def is_configured(self):
        return self._configured

    def is_enabled(self):
        return self._enabled

    def set_enabled(self, enabled):
        self._enabled = bool(enabled)

    def on_event(self, event):
        if self._raises:
            raise RuntimeError("boom")
        self.calls.append(event)


def _jpeg(color=(10, 20, 30), size=(8, 8)) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG")
    return buf.getvalue()


# ======================================================================
# framework — registry
# ======================================================================


def test_registry_lists_slack():
    keys = [i.key for i in registry.all_integrations()]
    assert "slack" in keys
    assert registry.get("slack") is slack.INSTANCE


def test_registry_register_requires_key():
    with pytest.raises(ValueError):
        registry.register(_FakeIntegration(""))


def test_status_rows_has_slack_shape():
    rows = registry.status_rows()
    slack_row = next(r for r in rows if r["key"] == "slack")
    for field in ("display_name", "configured", "enabled", "severity", "detail"):
        assert field in slack_row


# ======================================================================
# framework — dispatcher
# ======================================================================


def _disp(events, *, targets=None, clock=None, min_interval=60.0):
    """Build a dispatcher with injected ring reader / enabled set / clock.

    ``events`` may be a list (static) or a callable returning the current list
    (so a test can grow the ring between ticks).
    """
    reader = (lambda: list(events())) if callable(events) else (lambda: list(events))
    return IntegrationDispatcher(
        min_interval_s=min_interval,
        read_events=reader,
        enabled_provider=(lambda: list(targets or [])),
        monotonic=(clock or (lambda: 0.0)),
    )


def test_dispatcher_tails_from_eof_no_replay():
    """First tick primes to EOF WITHOUT delivering pre-existing history."""
    fake = _FakeIntegration("fake")
    ring = [{"ts": 1.0, "role": "user", "text": "old"}]
    d = _disp(ring, targets=[fake])
    v = d.tick()
    assert v["verdict"] == "primed"
    assert fake.calls == []  # history not replayed
    # A second tick with no new events is a no-op.
    assert d.tick()["verdict"] == "noop"
    assert fake.calls == []


def test_dispatcher_delivers_only_new_events_newest_only():
    fake = _FakeIntegration("fake")
    ring = [{"ts": 1.0, "role": "user", "text": "old"}]
    d = _disp(lambda: ring, targets=[fake], min_interval=0.0)
    assert d.tick()["verdict"] == "primed"
    ring.append({"ts": 2.0, "role": "user", "text": "newer"})
    ring.append({"ts": 3.0, "role": "user", "text": "newest"})
    v = d.tick()
    assert v["verdict"] == "delivered"
    assert v["fanned"] == 1
    # Only the NEWEST new event is delivered (not a backlog flush).
    assert [c["text"] for c in fake.calls] == ["newest"]


def test_dispatcher_debounce_with_injected_clock():
    fake = _FakeIntegration("fake")
    ring = [{"ts": 1.0, "role": "user", "text": "p"}]
    now = {"t": 100.0}
    d = _disp(lambda: ring, targets=[fake], clock=lambda: now["t"], min_interval=60.0)
    assert d.tick()["verdict"] == "primed"

    ring.append({"ts": 2.0, "role": "user", "text": "first"})
    assert d.tick()["verdict"] == "delivered"
    assert len(fake.calls) == 1

    # Still inside the 60s window → next new event is debounced (dropped).
    now["t"] = 130.0
    ring.append({"ts": 3.0, "role": "user", "text": "drop-me"})
    assert d.tick()["verdict"] == "debounced"
    assert len(fake.calls) == 1

    # Window elapsed → a further new event delivers again.
    now["t"] = 200.0
    ring.append({"ts": 4.0, "role": "user", "text": "second"})
    assert d.tick()["verdict"] == "delivered"
    assert [c["text"] for c in fake.calls] == ["first", "second"]


def test_dispatcher_fans_out_to_enabled_only():
    on = _FakeIntegration("on", enabled=True)
    off = _FakeIntegration("off", enabled=False)
    # The dispatcher receives only the enabled set from its provider; emulate
    # the registry filter by handing it only `on`.
    ring = [{"ts": 1.0, "role": "user", "text": "p"}]
    d = _disp(lambda: ring, targets=[on], min_interval=0.0)
    d.tick()
    ring.append({"ts": 2.0, "role": "user", "text": "x"})
    d.tick()
    assert len(on.calls) == 1
    assert off.calls == []


def test_dispatcher_idle_when_nothing_enabled():
    ring = [{"ts": 1.0, "role": "user", "text": "p"}]
    d = _disp(lambda: ring, targets=[], min_interval=0.0)
    d.tick()
    ring.append({"ts": 2.0, "role": "user", "text": "x"})
    v = d.tick()
    assert v["verdict"] == "idle"
    assert v["fanned"] == 0


def test_dispatcher_survives_raising_integration():
    boom = _FakeIntegration("boom", raises=True)
    good = _FakeIntegration("good")
    ring = [{"ts": 1.0, "role": "user", "text": "p"}]
    d = _disp(lambda: ring, targets=[boom, good], min_interval=0.0)
    d.tick()
    ring.append({"ts": 2.0, "role": "user", "text": "x"})
    v = d.tick()  # must NOT raise
    assert v["verdict"] == "delivered"
    assert v["fanned"] == 1  # only `good` succeeded; boom swallowed
    assert len(good.calls) == 1


def test_dispatcher_read_failure_is_non_fatal():
    def boom_reader():
        raise IOError("ring gone")

    d = IntegrationDispatcher(read_events=boom_reader,
                              enabled_provider=lambda: [])
    assert d.tick()["verdict"] == "primed"  # empty read → primes to nothing
    assert d.tick()["verdict"] == "noop"


def test_dispatcher_survives_backward_clock_step():
    """A backward NTP step (ts drops below the high-water mark) must NOT
    silently drop legitimately new events.

    Setup: prime with an event at ts=1000, then add a NEW event at ts=999
    (simulating a backward clock adjustment). The new event should be
    delivered, not dropped.
    """
    fake = _FakeIntegration("fake")
    ring = [{"ts": 1000.0, "role": "user", "text": "first"}]
    d = _disp(lambda: ring, targets=[fake], min_interval=0.0)
    assert d.tick()["verdict"] == "primed"

    # Simulate a backward NTP step: new event has a lower ts than the primed hwm.
    ring.append({"ts": 999.0, "role": "user", "text": "after-ntp-backward"})
    v = d.tick()
    assert v["verdict"] == "delivered", (
        f"expected delivered (not dropped) but got {v['verdict']!r}"
    )
    assert [c["text"] for c in fake.calls] == ["after-ntp-backward"]


def test_registry_enabled_integrations_filters_and_survives_raise():
    class _Raiser(_FakeIntegration):
        def is_enabled(self):
            raise RuntimeError("predicate boom")

    registry.register(_FakeIntegration("zz-on", enabled=True, configured=True))
    registry.register(_FakeIntegration("zz-off", enabled=False, configured=True))
    registry.register(_Raiser("zz-raise"))
    try:
        keys = {i.key for i in registry.enabled_integrations()}
        assert "zz-on" in keys
        assert "zz-off" not in keys
        assert "zz-raise" not in keys  # raising predicate skipped, not fatal
    finally:
        # leave the global registry as we found it
        for k in ("zz-on", "zz-off", "zz-raise"):
            registry._REGISTRY.pop(k, None)


# ======================================================================
# slack — config + predicates
# ======================================================================


def test_slack_not_configured_by_default():
    # autouse fixtures clear tokens + config file
    assert slack.INSTANCE.is_configured() is False
    assert slack.INSTANCE.is_enabled() is False
    st = slack.INSTANCE.status()
    assert st["severity"] == "not-configured"


def test_slack_config_roundtrip(tmp_path):
    cfg = slack.set_config(enabled=True, channel_id="C123",
                           public_base_url="https://x/")
    assert cfg["enabled"] is True
    assert cfg["channel_id"] == "C123"
    assert cfg["public_base_url"] == "https://x"  # trailing slash trimmed
    # persisted to the (tmp-redirected) file
    assert slack.CONFIG_FILE.exists()
    on_disk = json.loads(slack.CONFIG_FILE.read_text())
    assert on_disk["channel_id"] == "C123"
    # fresh read sees it
    assert slack.config()["channel_id"] == "C123"


def test_slack_env_precedence_file_over_env(monkeypatch):
    monkeypatch.setenv("SLACK_CHANNEL_ID", "C-ENV")
    assert slack.config()["channel_id"] == "C-ENV"  # env tier
    slack.set_config(channel_id="C-FILE")
    assert slack.config()["channel_id"] == "C-FILE"  # file overrides env


def test_slack_is_configured_needs_token_and_channel(monkeypatch):
    slack.set_config(channel_id="C123")
    assert slack.INSTANCE.is_configured() is False  # no token yet
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    assert slack.INSTANCE.is_configured() is True
    # app token is NOT required for configured-ness
    assert slack.INSTANCE.is_enabled() is False
    slack.set_config(enabled=True)
    assert slack.INSTANCE.is_enabled() is True


def test_slack_status_severity_states(monkeypatch):
    # not-configured
    assert slack.INSTANCE.status()["severity"] == "not-configured"
    # idle (configured + healthy + disabled)
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    slack.set_config(channel_id="C123", enabled=False)
    assert slack.INSTANCE.status()["severity"] == "idle"
    # ready (enabled)
    slack.set_config(enabled=True)
    assert slack.INSTANCE.status()["severity"] == "ready"


# ======================================================================
# slack — masked secret status (canary)
# ======================================================================


def test_secret_status_masks_and_never_leaks_token(monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    monkeypatch.setenv("SLACK_APP_TOKEN", CANARY_APP_TOKEN)
    st = slack.INSTANCE.secret_status()
    blob = json.dumps(st)
    assert CANARY_TOKEN not in blob
    assert CANARY_APP_TOKEN not in blob
    bot = st["SLACK_BOT_TOKEN"]
    assert bot["set"] is True
    assert bot["length"] == len(CANARY_TOKEN)
    assert bot["last4"] == CANARY_TOKEN[-4:]
    # the full status() payload also must not carry the value
    assert CANARY_TOKEN not in json.dumps(slack.INSTANCE.status())


def test_mask_unset_and_short():
    assert slack._mask("") == {"set": False, "length": 0, "last4": ""}
    assert slack._mask("ab") == {"set": True, "length": 2, "last4": ""}


# ======================================================================
# slack — summary + deep link
# ======================================================================


def test_build_summary_includes_fields_and_deeplink():
    s = slack.build_summary(
        {"text": "hello", "intent": "greet",
         "primitives": ["wave", "smile"], "intensity": 0.5},
        base_url="https://host/",
    )
    assert "hello" in s
    assert "greet" in s
    assert "wave, smile" in s
    assert "0.50" in s
    assert "https://host/diary" in s


def test_build_summary_omits_link_without_base_url():
    s = slack.build_summary({"text": "x"}, base_url="")
    assert "/diary" not in s


def test_build_summary_truncates_long_text():
    long = "z" * 600
    s = slack.build_summary({"text": long})
    assert "…" in s
    assert len(s) < 600


# ======================================================================
# slack — GIF / still assembly (N / 1 / 0 frames)
# ======================================================================


def test_assemble_animation_zero_frames():
    data, kind = slack.assemble_animation([])
    assert data is None
    assert kind == "none"


def test_assemble_animation_single_frame_is_still():
    one = _jpeg()
    data, kind = slack.assemble_animation([one])
    assert kind == "still"
    assert data == one


def test_assemble_animation_multi_frame_is_gif():
    frames = [_jpeg((255, 0, 0)), _jpeg((0, 255, 0)), _jpeg((0, 0, 255))]
    data, kind = slack.assemble_animation(frames)
    assert kind == "gif"
    assert data[:6] in (b"GIF87a", b"GIF89a")


def test_assemble_animation_degrades_to_still_without_encoder(monkeypatch):
    # Force both encoders to report unavailable → degrade to latest still.
    monkeypatch.setattr(slack, "_gif_via_pillow", lambda frames: None)
    monkeypatch.setattr(slack, "_gif_via_cv2", lambda frames: None)
    frames = [_jpeg((1, 1, 1)), _jpeg((2, 2, 2))]
    data, kind = slack.assemble_animation(frames)
    assert kind == "still"
    assert data == frames[-1]


# ======================================================================
# slack — on_event (mocked upload) + best-effort
# ======================================================================


def _configure_slack(monkeypatch, *, enabled=True):
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    slack.set_config(channel_id="C123", public_base_url="https://host",
                     enabled=enabled)


def test_on_event_noops_when_disabled(monkeypatch):
    _configure_slack(monkeypatch, enabled=False)
    calls = []
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda self, ch, text: calls.append(("msg", ch, text)) or {"ok": True})
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda self, *a, **k: calls.append(("up",)) or {"ok": True})
    slack.INSTANCE.on_event({"ts": 1.0, "text": "x"})
    assert calls == []  # not enabled → no network


def test_on_event_utterance_is_text_only_no_gallery_gif(monkeypatch):
    """Issue #99 — utterance summaries post text only; gallery GIFs stay off."""
    _configure_slack(monkeypatch, enabled=True)
    monkeypatch.setattr(slack, "_latest_frames",
                        lambda n: [_jpeg((255, 0, 0)), _jpeg((0, 255, 0))])
    posted = {}
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda self, ch, text: posted.update(
                            ch=ch, text=text, token=self.bot_token) or {"ok": True})
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: pytest.fail(
                            "utterance summaries must be text only"))

    slack.INSTANCE.on_event({"ts": 1.0, "text": "hi", "intent": "greet",
                             "primitives": ["wave"], "intensity": 0.4})
    assert posted["ch"] == "C123"
    assert "greet" in posted["text"]
    assert "https://host/diary" in posted["text"]
    assert posted["token"] == CANARY_TOKEN


def test_on_event_text_only_when_no_frames(monkeypatch):
    _configure_slack(monkeypatch, enabled=True)
    monkeypatch.setattr(slack, "_latest_frames", lambda n: [])
    posted = {}
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda self, ch, text: posted.update(ch=ch, text=text) or {"ok": True})
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: pytest.fail("no frames → text only"))
    slack.INSTANCE.on_event({"ts": 1.0, "text": "solo"})
    assert posted["ch"] == "C123"
    assert "solo" in posted["text"]


def test_on_event_swallows_all_failures(monkeypatch):
    _configure_slack(monkeypatch, enabled=True)
    monkeypatch.setattr(slack, "_latest_frames", lambda n: [])

    attempts = []

    def boom(self, ch, text):
        attempts.append((ch, text))
        raise RuntimeError("network exploded")

    monkeypatch.setattr(slack.SlackClient, "post_message", boom)
    # MUST NOT raise — contract is best-effort
    slack.INSTANCE.on_event({"ts": 1.0, "text": "x"})
    # The failure was swallowed at the network seam, not skipped earlier: it did
    # reach post_message before the raise was caught.
    assert attempts


def test_detection_event_skips_low_confidence_yolo(monkeypatch):
    """A 0.459 YOLO-only dog must not upload — notify floor is 0.70."""
    _configure_slack(monkeypatch, enabled=True)
    slack.set_config(post_detections=True)
    monkeypatch.setattr(slack, "_guard_mode_engaged", lambda: True)
    calls = []
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: calls.append("up") or {"ok": True})
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda *a, **k: calls.append("msg") or {"ok": True})
    slack.INSTANCE.on_event({
        "type": "detection",
        "id": "1787119580638-0010",
        "labels": ["dog"],
        "detections": [{"label": "dog", "confidence": 0.459, "source": "yolo"}],
        "consensus": "preliminary",
        "jpeg": b"\xff\xd8\xff\xd9",
    })
    assert calls == []


def test_detection_event_posts_high_confidence_or_verified(monkeypatch):
    _configure_slack(monkeypatch, enabled=True)
    slack.set_config(post_detections=True)
    monkeypatch.setattr(slack, "_guard_mode_engaged", lambda: True)
    uploaded = []

    def fake_upload(self, channel, *, data, filename, title, initial_comment):
        uploaded.append(initial_comment)
        return {"ok": True}

    monkeypatch.setattr(slack.SlackClient, "upload_file", fake_upload)
    slack.INSTANCE.on_event({
        "type": "detection",
        "id": "hi-conf",
        "labels": ["person"],
        "detections": [{"label": "person", "confidence": 0.91, "source": "yolo"}],
        "jpeg": b"\xff\xd8\xff\xd9",
    })
    slack.INSTANCE.on_event({
        "type": "detection",
        "id": "llm-ok",
        "labels": ["holding_weapon"],
        "detections": [{"label": "holding_weapon", "source": "llm"}],
        "consensus": "verified",
        "jpeg": b"\xff\xd8\xff\xd9",
    })
    # A verified dog is an outdoor class — must not Slack.
    slack.INSTANCE.on_event({
        "type": "detection",
        "id": "llm-dog",
        "labels": ["dog"],
        "detections": [{"label": "dog", "source": "llm"}],
        "consensus": "verified",
        "jpeg": b"\xff\xd8\xff\xd9",
    })
    assert len(uploaded) == 2
    assert "someone is here" in uploaded[0].lower() or "person" in uploaded[0].lower()
    assert "weapon" in uploaded[1].lower()


def test_detection_event_skips_when_guard_off(monkeypatch):
    """post_detections outside guard mode posts nothing visual."""
    _configure_slack(monkeypatch, enabled=True)
    slack.set_config(post_detections=True)
    monkeypatch.setattr(slack, "_guard_mode_engaged", lambda: False)
    calls = []
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: calls.append("up") or {"ok": True})
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda *a, **k: calls.append("msg") or {"ok": True})
    slack.INSTANCE.on_event({
        "type": "detection",
        "id": "outside-guard",
        "labels": ["person"],
        "detections": [{"label": "person", "confidence": 0.91, "source": "yolo"}],
        "jpeg": b"\xff\xd8\xff\xd9",
    })
    assert calls == []


def test_active_mode_slack_posts_nothing_visual(monkeypatch):
    """Active-mode detections must not upload camera frames (issue #99)."""
    _configure_slack(monkeypatch, enabled=True)
    slack.set_config(post_detections=True)
    uploaded = []
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: uploaded.append("up") or {"ok": True})
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    Guardian._try_post_active_slack(
        object(), b"\xff\xd8\xff\xd9", labels=["person"], desc="someone")
    assert uploaded == []


def test_slack_unprefixed_config_default_and_roundtrip():
    assert slack.config()["slack_unprefixed"] == "classify"
    cfg = slack.set_config(slack_unprefixed="ignore")
    assert cfg["slack_unprefixed"] == "ignore"
    assert json.loads(slack.CONFIG_FILE.read_text())["slack_unprefixed"] == "ignore"
    slack.set_config(slack_unprefixed="bogus")
    assert slack.config()["slack_unprefixed"] == "classify"


# ======================================================================
# slack — SlackClient HTTP (mocked at the urlopen seam)
# ======================================================================


def test_slackclient_post_message_mocked(monkeypatch):
    c = slack.SlackClient(CANARY_TOKEN)
    seen = {}

    def fake_urlopen(self, req):
        seen["url"] = req.full_url
        seen["auth"] = req.headers.get("Authorization")
        return 200, json.dumps({"ok": True, "ts": "1.2"}).encode()

    monkeypatch.setattr(slack.SlackClient, "_urlopen", fake_urlopen)
    res = c.post_message("C9", "hi")
    assert res["ok"] is True
    assert seen["url"].endswith("/chat.postMessage")
    assert seen["auth"] == f"Bearer {CANARY_TOKEN}"


def test_slackclient_upload_flow_mocked(monkeypatch):
    c = slack.SlackClient(CANARY_TOKEN)
    steps = []

    def fake_urlopen(self, req):
        url = req.full_url
        steps.append(url)
        if url.endswith("getUploadURLExternal"):
            return 200, json.dumps(
                {"ok": True, "upload_url": "https://files/upload/x",
                 "file_id": "F123"}).encode()
        if "files/upload" in url:  # the PUT to the pre-signed URL
            return 200, b""
        if url.endswith("completeUploadExternal"):
            return 200, json.dumps({"ok": True}).encode()
        return 404, b"{}"

    monkeypatch.setattr(slack.SlackClient, "_urlopen", fake_urlopen)
    res = c.upload_file("C9", data=b"gifbytes", filename="r.gif",
                        title="t", initial_comment="hi")
    assert res["ok"] is True
    assert any("getUploadURLExternal" in s for s in steps)
    assert any("completeUploadExternal" in s for s in steps)


def test_slackclient_transport_error_is_swallowed(monkeypatch):
    c = slack.SlackClient(CANARY_TOKEN)

    def boom(self, req):
        raise OSError("dns fail")

    monkeypatch.setattr(slack.SlackClient, "_urlopen", boom)
    res = c.post_message("C9", "hi")
    assert res["ok"] is False
    assert "transport_error" in res["error"]


def test_send_test_message_not_configured():
    # default: unconfigured → returns not_configured, no network
    assert slack.INSTANCE.send_test_message() == {"ok": False, "error": "not_configured"}


def test_send_test_message_mocked(monkeypatch):
    _configure_slack(monkeypatch, enabled=False)  # configured but disabled is fine for a test post
    posted = {}
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda self, ch, text: posted.update(ch=ch, text=text) or {"ok": True})
    res = slack.INSTANCE.send_test_message()
    assert res["ok"] is True
    assert posted["ch"] == "C123"


# ======================================================================
# routes — render / config / secret / test / auth
# ======================================================================


@pytest.fixture
def client():
    return TestClient(server.app)


def test_integrations_page_renders_with_testids(client):
    r = client.get("/integrations")
    assert r.status_code == 200
    html = r.text
    assert 'data-testid="integrations-table"' in html
    assert 'data-testid="integration-row-slack"' in html
    assert 'data-testid="slack-panel"' in html
    assert 'data-testid="slack-enabled-toggle"' in html
    assert 'data-testid="slack-channel-id"' in html
    assert 'data-testid="slack-public-base-url"' in html
    assert 'data-testid="slack-bot-token-set"' in html
    assert 'data-testid="slack-send-test"' in html


def test_integrations_page_badge_not_configured(client):
    r = client.get("/integrations")
    assert 'data-testid="integration-badge-slack"' in r.text
    assert "not configured" in r.text


def test_integrations_page_badge_ready_when_enabled(client, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    slack.set_config(channel_id="C123", enabled=True)
    r = client.get("/integrations")
    # severity 'ready' badge text is "enabled"
    assert ">enabled<" in r.text


def test_integrations_page_never_leaks_token(client, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    monkeypatch.setenv("SLACK_APP_TOKEN", CANARY_APP_TOKEN)
    slack.set_config(channel_id="C123", enabled=True)
    r = client.get("/integrations")
    assert CANARY_TOKEN not in r.text
    assert CANARY_APP_TOKEN not in r.text
    # the masked last4 is what surfaces instead
    assert CANARY_TOKEN[-4:] in r.text


def test_config_route_roundtrip(client):
    r = client.post("/integrations/config", data={
        "key": "slack", "channel_id": "C777",
        "public_base_url": "https://h/", "enabled": "1"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["config"]["channel_id"] == "C777"
    assert body["config"]["enabled"] is True
    # persisted to the tmp-redirected file
    assert slack.config()["channel_id"] == "C777"


def test_config_route_unknown_integration(client):
    r = client.post("/integrations/config", data={"key": "discord"})
    assert r.status_code == 400
    assert "discord" in r.json()["error"]


def test_secret_route_set_and_clear_roundtrip(client, monkeypatch, tmp_path):
    # point the credentials .env at a writable tmp file
    env = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", env)

    r = client.post("/integrations/secret", data={
        "key": "SLACK_BOT_TOKEN", "value": CANARY_TOKEN, "action": "set"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    # response carries the masked descriptor, NOT the value
    assert CANARY_TOKEN not in json.dumps(body)
    assert body["masked"]["set"] is True
    assert body["masked"]["last4"] == CANARY_TOKEN[-4:]
    # written to .env
    assert CANARY_TOKEN in env.read_text()

    # now clear
    r = client.post("/integrations/secret", data={
        "key": "SLACK_BOT_TOKEN", "action": "clear"})
    assert r.status_code == 200
    assert r.json()["masked"]["set"] is False


def test_secret_route_rejects_unmanaged_key(client):
    r = client.post("/integrations/secret", data={
        "key": "OPENAI_API_KEY", "value": "x", "action": "set"})
    assert r.status_code == 400
    assert "not managed" in r.json()["error"]


def test_secret_route_set_requires_value(client):
    r = client.post("/integrations/secret", data={
        "key": "SLACK_BOT_TOKEN", "action": "set"})
    assert r.status_code == 400
    assert "value required" in r.json()["error"]


def test_test_route_not_configured(client):
    r = client.post("/integrations/test", data={"key": "slack"})
    assert r.status_code == 400
    assert r.json()["error"] == "not_configured"


def test_test_route_mocked_success(client, monkeypatch):
    monkeypatch.setenv("SLACK_BOT_TOKEN", CANARY_TOKEN)
    slack.set_config(channel_id="C123", enabled=False)
    monkeypatch.setattr(slack.SlackClient, "post_message",
                        lambda self, ch, text: {"ok": True, "ts": "9.9"})
    r = client.post("/integrations/test", data={"key": "slack"})
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_test_route_unknown_integration(client):
    r = client.post("/integrations/test", data={"key": "nope"})
    assert r.status_code == 400


# ---- auth tiers (M49.6 enforce mode) ---------------------------------


@pytest.fixture
def enforce_auth(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token-test")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token-test")


@pytest.fixture
def lan_client():
    """Non-loopback client IP so the loopback bypass doesn't short-circuit auth."""
    return TestClient(server.app, client=("192.0.2.5", 12345))


def test_secret_route_requires_admin_tier(enforce_auth, lan_client, tmp_path, monkeypatch):
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", tmp_path / ".env")
    data = {"key": "SLACK_BOT_TOKEN", "value": CANARY_TOKEN, "action": "set"}
    r = lan_client.post("/integrations/secret", data=data)
    assert r.status_code == 401  # anon
    r = lan_client.post("/integrations/secret", data=data,
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 401  # family insufficient for a secret write
    r = lan_client.post("/integrations/secret", data=data,
                        headers={"Authorization": "Bearer adm-token-test"})
    assert r.status_code == 200


def test_config_route_is_family_tier(enforce_auth, lan_client):
    data = {"key": "slack", "channel_id": "C1"}
    r = lan_client.post("/integrations/config", data=data)
    assert r.status_code == 401  # anon blocked
    r = lan_client.post("/integrations/config", data=data,
                        headers={"Authorization": "Bearer fam-token-test"})
    assert r.status_code == 200  # family is enough


def test_test_route_is_family_tier(enforce_auth, lan_client):
    data = {"key": "slack"}
    r = lan_client.post("/integrations/test", data=data)
    assert r.status_code == 401  # anon blocked
    r = lan_client.post("/integrations/test", data=data,
                        headers={"Authorization": "Bearer fam-token-test"})
    # authed family; just not configured → 400 (NOT 401)
    assert r.status_code == 400


def test_on_event_falls_back_to_text_when_upload_fails(monkeypatch):
    """Regression: a failed GIF/still upload used to be logged + dropped,
    losing the analysis summary. It must degrade to a text post (the documented
    GIF -> still -> TEXT ladder)."""
    _configure_slack(monkeypatch, enabled=True)
    monkeypatch.setattr(slack, "_latest_frames",
                        lambda n: [_jpeg((255, 0, 0)), _jpeg((0, 255, 0))])
    posted = {}
    monkeypatch.setattr(slack.SlackClient, "upload_file",
                        lambda *a, **k: {"ok": False, "error": "upload_failed"})
    monkeypatch.setattr(
        slack.SlackClient, "post_message",
        lambda self, ch, text: posted.update(ch=ch, text=text) or {"ok": True})
    slack.INSTANCE.on_event({"ts": 1.0, "text": "hi", "intent": "greet"})
    assert posted.get("ch") == "C123"       # fell back to text (was dropped)
    assert "greet" in posted["text"]


def test_dispatcher_same_ts_delivers_last_appended():
    """On equal-ts events (one coarse clock tick) the LATEST-appended utterance
    is delivered, not the first — max(key=ts) was first-wins on ties (delivering
    the older of the pair)."""
    fake = _FakeIntegration("fake")
    ring = [{"ts": 1.0, "role": "user", "text": "old"}]
    d = _disp(lambda: ring, targets=[fake], min_interval=0.0)
    assert d.tick()["verdict"] == "primed"
    ring.append({"ts": 5.0, "role": "user", "text": "first-same-ts"})
    ring.append({"ts": 5.0, "role": "user", "text": "second-same-ts"})
    v = d.tick()
    assert v["verdict"] == "delivered"
    assert [c["text"] for c in fake.calls] == ["second-same-ts"]
