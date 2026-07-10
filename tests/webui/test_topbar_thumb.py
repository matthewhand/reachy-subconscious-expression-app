"""M94 — contract tests for the top-bar camera-capture thumbnail.

Covers (same pure-contract style as tests/test_hud_2d.py — no browser):
  - the persistent default-ON toggle module (webui/topbar_thumb.py): both
    bools default on, round-trip, persist, and parse junk safely
  - the /config/topbar_thumb registry entry (defaults, round-trip, partial
    writes, bad-body 400, prefer_cv greyed/enabled_by the master toggle)
  - the read-only GET /guard/latest_capture route: newest-by-time vs
    prefer-detection selection (incl. fallback when nothing was detected),
    empty gallery -> 404, metadata-only payload whose `url` round-trips
    through the EXISTING gallery image route
  - PRIVACY PARITY with /guard/gallery: same auth tier (structural pin on
    the route dependencies + behavioural 401/200 pin under enforce mode),
    and — exactly like the gallery, UNLIKE /guard/stream — NOT gated on
    guard mode being currently engaged
  - base.html renders the thumbnail markup + polling script on every page
    only while the toggle is on, embedding the prefer_cv flag
  - /static/topbar_thumb.js is servable and carries the documented contract
    (poll target, >=10 s cadence, window.topbarThumb factory)

Hermetic: the gallery dir and both toggle files are redirected per-test;
nothing touches real /tmp or ~/.local/state.
"""

from __future__ import annotations

import re

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.guard.gallery import GuardGallery
from reachy_subconscious_expression_app.webui import server, topbar_thumb as tt


FAKE_JPEG = b"\xff\xd8\xff\xe0THUMBBYTES\xff\xd9"
PERSON = {"label": "person", "confidence": 0.91, "bbox": [1, 2, 3, 4]}
CAT = {"label": "cat", "confidence": 0.55, "bbox": [5, 6, 7, 8]}


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """Redirect the persistent toggle files + gallery dir into tmp."""
    monkeypatch.setattr(tt, "THUMB_FILE", tmp_path / "topbar-thumb")
    monkeypatch.setattr(tt, "PREFER_CV_FILE", tmp_path / "topbar-thumb-prefer-cv")
    monkeypatch.setenv("REACHY_GUARD_GALLERY_DIR", str(tmp_path / "g"))


# --- 1. the toggle module ----------------------------------------------------


def test_both_toggles_default_on_when_files_missing():
    assert not tt.THUMB_FILE.exists() and not tt.PREFER_CV_FILE.exists()
    assert tt.enabled() is True
    assert tt.prefer_cv() is True


def test_set_enabled_roundtrip_and_persistence():
    tt.set_enabled(False)
    assert tt.enabled() is False
    assert tt.THUMB_FILE.read_text().strip() == "off"     # survives reboot
    tt.set_enabled(True)
    assert tt.enabled() is True
    assert tt.THUMB_FILE.read_text().strip() == "on"


def test_set_prefer_cv_roundtrip_and_persistence():
    tt.set_prefer_cv(False)
    assert tt.prefer_cv() is False
    assert tt.PREFER_CV_FILE.read_text().strip() == "off"
    tt.set_prefer_cv(True)
    assert tt.prefer_cv() is True
    assert tt.PREFER_CV_FILE.read_text().strip() == "on"


def test_toggles_are_independent():
    tt.set_enabled(False)
    assert tt.prefer_cv() is True          # untouched by the other flag
    tt.set_prefer_cv(False)
    tt.set_enabled(True)
    assert tt.prefer_cv() is False


@pytest.mark.parametrize("raw,expected", [
    ("off", False), ("0", False), ("false", False), ("no", False),
    ("OFF\n", False),
    ("on", True), ("1", True), ("true", True),
    ("", True), ("wibble", True),   # default-ON bias: junk never hides it
])
def test_enabled_parses_file_contents(raw, expected):
    tt.THUMB_FILE.write_text(raw)
    assert tt.enabled() is expected


# --- 2. the registry entry ---------------------------------------------------


def test_config_defaults_both_on(client):
    b = client.get("/config/topbar_thumb").json()
    assert b["ok"] is True
    assert b["value"] == {"enabled": True, "prefer_cv": True}


def test_config_put_roundtrips_each_flag(client):
    r = client.put("/config/topbar_thumb",
                   json={"enabled": False, "prefer_cv": True})
    assert r.status_code == 200
    assert r.json()["value"] == {"enabled": False, "prefer_cv": True}
    assert tt.enabled() is False and tt.prefer_cv() is True

    # Partial write only touches the named flag.
    r = client.put("/config/topbar_thumb", json={"prefer_cv": False})
    assert r.status_code == 200
    assert r.json()["value"] == {"enabled": False, "prefer_cv": False}


def test_config_put_rejects_bad_body(client):
    r = client.put("/config/topbar_thumb", json={"nope": 1})
    assert r.status_code == 400
    assert r.json()["ok"] is False
    assert tt.enabled() is True            # untouched


def test_registry_spec_greys_prefer_cv_behind_master_toggle(client):
    """The generic Settings UI greys/disables any field whose `enabled_by`
    bool is off — pin that prefer_cv declares that dependency and that the
    entry auto-saves like the other pure-toggle settings."""
    specs = {s["key"]: s for s in client.get("/config").json()["settings"]}
    s = specs["topbar_thumb"]
    assert s["auto_save"] is True
    fields = {f["name"]: f for f in s["fields"]}
    assert fields["enabled"]["type"] == "bool"
    assert fields["prefer_cv"]["type"] == "bool"
    assert fields["prefer_cv"]["enabled_by"] == "enabled"


def test_settings_template_disables_enabled_by_bools(client):
    """The settings.html generic renderer must carry the bool enabled_by
    grey-out (added for M94's prefer_cv; benefits every future setting)."""
    page = client.get("/settings").text
    assert ":disabled=\"f.enabled_by && !s.value[f.enabled_by]\"" in page


# --- 3. /guard/latest_capture route contract ---------------------------------


def test_latest_capture_404_when_gallery_empty(client):
    r = client.get("/guard/latest_capture")
    assert r.status_code == 404
    assert r.json()["ok"] is False
    r = client.get("/guard/latest_capture?prefer_detection=1")
    assert r.status_code == 404


def test_latest_capture_default_is_newest_by_time(client):
    g = GuardGallery()
    old = g.save(FAKE_JPEG, ts=10.0)
    g.annotate(old, [PERSON])              # detection on the OLDER frame
    new = g.save(FAKE_JPEG, ts=20.0)       # newest has none

    b = client.get("/guard/latest_capture").json()
    assert b["ok"] is True
    assert b["id"] == new and b["ts"] == 20.0
    assert b["detections"] == [] and b["via_detection"] is False
    assert b["url"] == f"/guard/gallery/image/{new}"


def test_latest_capture_prefer_detection_picks_newest_labelled(client):
    g = GuardGallery()
    oldest = g.save(FAKE_JPEG, ts=10.0)
    g.annotate(oldest, [CAT])
    mid = g.save(FAKE_JPEG, ts=20.0)
    g.annotate(mid, [PERSON, CAT])
    g.save(FAKE_JPEG, ts=30.0)             # newest, unlabelled

    b = client.get("/guard/latest_capture?prefer_detection=1").json()
    assert b["id"] == mid and b["ts"] == 20.0          # newest WITH detection
    assert b["via_detection"] is True
    assert b["detections"] == ["person", "cat"]        # labels, in order


def test_latest_capture_prefer_detection_falls_back_to_newest(client):
    g = GuardGallery()
    g.save(FAKE_JPEG, ts=10.0)
    newest = g.save(FAKE_JPEG, ts=20.0)    # nothing labelled anywhere

    b = client.get("/guard/latest_capture?prefer_detection=1").json()
    assert b["id"] == newest
    assert b["via_detection"] is False and b["detections"] == []


def test_latest_capture_url_serves_bytes_via_existing_gallery_route(client):
    """latest_capture is metadata-only; the bytes come from the EXISTING
    image route it points at (no second image-serving surface)."""
    g = GuardGallery()
    eid = g.save(FAKE_JPEG, ts=5.0)
    g.annotate(eid, [PERSON])

    b = client.get("/guard/latest_capture?prefer_detection=1").json()
    r = client.get(b["url"])
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/jpeg"
    assert r.content == FAKE_JPEG


# --- 4. privacy parity with the gallery --------------------------------------


def _route_dep_names(path: str) -> list[str]:
    """The names of a route's Depends callables (e.g. require_tier_family)."""
    for route in server.app.routes:
        if getattr(route, "path", None) == path:
            return sorted(d.call.__name__ for d in route.dependant.dependencies)
    raise AssertionError(f"route {path} not found")


def test_latest_capture_has_exactly_the_gallery_auth_dependencies():
    """STRUCTURAL pin: the thumbnail route carries the IDENTICAL dependency
    list as /guard/gallery (FAMILY tier) — if the gallery's gating ever
    changes shape, this fails and the thumbnail must follow."""
    assert _route_dep_names("/guard/latest_capture") == \
        _route_dep_names("/guard/gallery")
    assert "require_tier_family" in _route_dep_names("/guard/latest_capture")


def test_latest_capture_not_gated_on_guard_mode_like_gallery(client):
    """The M86 privacy model: /guard/stream refuses (403) unless guard mode
    is CURRENTLY engaged; the gallery (a historical record) answers anyway.
    The thumbnail route mirrors the GALLERY exactly — same inputs, gallery
    200 <=> latest_capture 200, while the stream refuses."""
    GuardGallery().save(FAKE_JPEG, ts=1.0)
    # conftest redirects the guardian state file to tmp -> not engaged.
    assert client.get("/guard/status").json()["guard_mode_engaged"] is False
    assert client.get("/guard/stream").status_code == 403       # stream: gated
    assert client.get("/guard/gallery").status_code == 200      # gallery: open
    assert client.get("/guard/latest_capture").status_code == 200   # parity


@pytest.mark.parametrize("path", ["/guard/gallery", "/guard/latest_capture"])
def test_auth_refusal_parity_lan_client_enforce(monkeypatch, path):
    """BEHAVIOURAL pin under enforce mode: from a LAN client with no token,
    the thumbnail route 401s exactly like the gallery; with the family
    token both answer. (Loopback/testclient bypasses auth, hence the
    spoofed client tuple — same pattern as tests/test_auth_tiers.py.)"""
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token-m94")
    GuardGallery().save(FAKE_JPEG, ts=1.0)
    lan = TestClient(server.app, client=("10.0.0.5", 12345))

    r = lan.get(path, follow_redirects=False)
    assert r.status_code == 401                       # refused without token
    r = lan.get(path, headers={"Authorization": "Bearer fam-token-m94"})
    assert r.status_code == 200                       # family token suffices


# --- 5. template rendering ----------------------------------------------------


@pytest.mark.parametrize("page", ["/overview", "/signals", "/settings", "/glance"])
def test_topbar_thumb_renders_on_every_page_when_on(client, page):
    r = client.get(page)
    assert r.status_code == 200
    assert 'data-testid="topbar-thumb"' in r.text
    assert 'data-testid="topbar-thumb-img"' in r.text
    assert 'data-testid="topbar-thumb-dot"' in r.text
    assert "/static/topbar_thumb.js" in r.text
    assert 'href="/glance?mode=guard"' in r.text      # click-through → Guard panel
    assert "topbarThumb(true)" in r.text              # prefer_cv default ON


def test_topbar_thumb_embeds_prefer_cv_flag(client):
    tt.set_prefer_cv(False)
    assert "topbarThumb(false)" in client.get("/overview").text


def test_topbar_thumb_hidden_when_toggled_off(client):
    tt.set_enabled(False)
    r = client.get("/overview")
    assert r.status_code == 200
    assert 'data-testid="topbar-thumb"' not in r.text
    # ZERO polling cost while off: the script tag itself is never emitted.
    assert "/static/topbar_thumb.js" not in r.text


def test_topbar_thumb_follows_config_api_roundtrip(client):
    client.put("/config/topbar_thumb", json={"enabled": False})
    assert 'data-testid="topbar-thumb"' not in client.get("/overview").text
    client.put("/config/topbar_thumb", json={"enabled": True})
    assert 'data-testid="topbar-thumb"' in client.get("/overview").text


# --- 6. the polling script ----------------------------------------------------


def test_topbar_thumb_js_served_with_contract(client):
    r = client.get("/static/topbar_thumb.js")
    assert r.status_code == 200
    assert "javascript" in r.headers["content-type"]
    js = r.text
    assert "window.topbarThumb" in js                 # Alpine factory exported
    assert "/guard/latest_capture?prefer_detection=" in js   # poll target
    # No other endpoint is contacted — bytes come via the payload's url.
    assert "/guard/gallery?" not in js


def test_topbar_thumb_js_poll_cadence_at_least_10s(client):
    js = client.get("/static/topbar_thumb.js").text
    m = re.search(r"POLL_MS\s*=\s*(\d+)", js)
    assert m, "POLL_MS constant missing"
    assert int(m.group(1)) >= 10_000                  # spec: gentle, >=10 s
