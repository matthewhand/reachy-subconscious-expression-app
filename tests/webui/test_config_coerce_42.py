"""Issue #42 — config API must not treat the string ``\"false\"`` as True,
and declared Field min/max must be enforced server-side.

Today ~20 registry setters do ``bool(v[\"enabled\"])``. In Python
``bool(\"false\")`` is True, so a form/LLM/curl that stringifies booleans
inverts the setting. Field.min / Field.max are advertised to the UI but
several setters only check a looser bound (e.g. active-mode grace ``> 0``
while the field declares ``min=1``).
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.behaviours import active_mode, antenna
from reachy_subconscious_expression_app.tts import normalize
from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import settings_registry as reg
from reachy_subconscious_expression_app.webui.auth import require_tier


@pytest.fixture
def client():
    return TestClient(server.app)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(antenna, "ANTENNA_LISTENING_FILE", tmp_path / "antenna")
    monkeypatch.setattr(antenna, "HARD_DISABLE", False)
    monkeypatch.setattr(active_mode, "ACTIVE_MODE_FILE", tmp_path / "active-mode.json")
    monkeypatch.setattr(normalize, "NORMALIZE_FILE", tmp_path / "tts-normalize.json")
    from reachy_subconscious_expression_app import notifications as notif_mod
    monkeypatch.setattr(notif_mod, "BATCH_SUMMARY_LLM_FILE", tmp_path / "batch-llm")


def test_put_string_false_does_not_enable_antenna(client):
    r = client.put("/config/antenna", json={"enabled": "false"})
    assert r.status_code == 200, r.text
    assert r.json()["value"]["enabled"] is False
    assert client.get("/config/antenna").json()["value"]["enabled"] is False


def test_put_string_true_enables_antenna(client):
    r = client.put("/config/antenna", json={"enabled": "true"})
    assert r.status_code == 200, r.text
    assert r.json()["value"]["enabled"] is True


def test_put_maybe_is_400(client):
    r = client.put("/config/antenna", json={"enabled": "maybe"})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_put_below_declared_field_min_is_400(client):
    """active-mode setter accepts grace > 0; Field.min is 1. Registry wins."""
    r = client.put("/config/active_mode", json={"presence_grace_s": 0.5})
    assert r.status_code == 400
    assert r.json()["ok"] is False


def test_as_bool_accepts_real_bools_and_common_strings():
    assert reg.as_bool(True) is True
    assert reg.as_bool(False) is False
    assert reg.as_bool("false") is False
    assert reg.as_bool("FALSE") is False
    assert reg.as_bool("0") is False
    assert reg.as_bool("no") is False
    assert reg.as_bool("true") is True
    assert reg.as_bool("1") is True
    assert reg.as_bool("yes") is True


def test_as_bool_rejects_garbage():
    with pytest.raises(ValueError):
        reg.as_bool("maybe")
    with pytest.raises(ValueError):
        reg.as_bool(None)


def test_every_bool_field_coerces_false_string_and_rejects_maybe():
    pairs = [
        (s.key, f.name)
        for s in reg.REGISTRY
        for f in s.fields
        if f.type == "bool"
    ]
    assert pairs, "registry has no bool fields"
    for key, name in pairs:
        cleaned, err = reg.coerce_fields(reg.by_key(key).fields, {name: "false"})
        assert cleaned is not None, f"{key}.{name}: {err}"
        assert cleaned[name] is False
        cleaned, err = reg.coerce_fields(reg.by_key(key).fields, {name: "maybe"})
        assert cleaned is None, f"{key}.{name} accepted 'maybe'"
        assert err


def test_admin_tier_setting_rejects_family_token(monkeypatch):
    """Registry ``tier`` must gate writes. A family token is not enough
    for an admin setting (issue #42). Uses a documentation TEST-NET address
    so this is not treated as loopback."""
    from dataclasses import replace

    orig = reg.by_key

    def _admin_antenna(key: str):
        s = orig(key)
        if s is not None and key == "antenna":
            return replace(s, tier="admin")
        return s

    monkeypatch.setattr(reg, "by_key", _admin_antenna)
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token")
    lan = TestClient(server.app, client=("203.0.113.10", 1))
    denied = lan.put(
        "/config/antenna",
        json={"enabled": True},
        headers={"Authorization": "Bearer fam-token"},
    )
    assert denied.status_code == 401
    allowed = lan.put(
        "/config/antenna",
        json={"enabled": True},
        headers={"Authorization": "Bearer adm-token"},
    )
    assert allowed.status_code == 200, allowed.text


def test_coerce_fields_rejects_nonfinite_numbers():
    fields = reg.by_key("guard_pan_interval").fields
    for raw in ("inf", "-inf", "nan", float("inf"), float("nan")):
        cleaned, err = reg.coerce_fields(fields, {"seconds": raw})
        assert cleaned is None, f"accepted non-finite {raw!r}"
        assert "finite" in err


def test_audio_normalize_target_zero_is_400_from_coerce_fields():
    """Setter range is (0, 1]; field min must match so 0 is rejected here."""
    fields = reg.by_key("audio_normalize").fields
    target = next(f for f in fields if f.name == "target")
    assert target.min == 0.05
    cleaned, err = reg.coerce_fields(fields, {"target": 0})
    assert cleaned is None
    assert "target" in err


@pytest.mark.parametrize("mode", ["off", "warn", "enforce"])
def test_require_tier_dep_is_awaitable_in_every_mode(mode, monkeypatch):
    """require_tier always returns an async def; mode is checked inside."""
    import inspect

    monkeypatch.setenv("REACHY_AUTH_MODE", mode)
    monkeypatch.setenv("REACHY_TOKEN", "fam-token")
    dep = require_tier("family")
    assert inspect.iscoroutinefunction(dep)
    result = dep(None)
    assert inspect.iscoroutine(result)
    result.close()


def test_delete_admin_tier_rejects_family_token(monkeypatch):
    from dataclasses import replace

    orig = reg.by_key

    def _admin_batch(key: str):
        s = orig(key)
        if s is not None and key == "notify_batch_summary_llm":
            return replace(s, tier="admin")
        return s

    monkeypatch.setattr(reg, "by_key", _admin_batch)
    monkeypatch.setenv("REACHY_AUTH_MODE", "enforce")
    monkeypatch.setenv("REACHY_TOKEN", "fam-token")
    monkeypatch.setenv("REACHY_ADMIN_TOKEN", "adm-token")
    lan = TestClient(server.app, client=("203.0.113.10", 1))
    denied = lan.delete(
        "/config/notify_batch_summary_llm",
        headers={"Authorization": "Bearer fam-token"},
    )
    assert denied.status_code == 401
    allowed = lan.delete(
        "/config/notify_batch_summary_llm",
        headers={"Authorization": "Bearer adm-token"},
    )
    assert allowed.status_code == 200, allowed.text


def test_delete_open_mode_works_without_token(monkeypatch):
    monkeypatch.setenv("REACHY_AUTH_MODE", "off")
    lan = TestClient(server.app, client=("203.0.113.10", 1))
    r = lan.delete("/config/notify_batch_summary_llm")
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
