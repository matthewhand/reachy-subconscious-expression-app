"""M16 — credentials catalog + .env writer tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app import credentials as creds


# ---- catalog ------------------------------------------------------------


def test_catalog_nonempty():
    assert len(creds.KNOWN_CREDENTIALS) > 0


def test_catalog_includes_expected_keys():
    keys = creds.known_keys()
    for required in ("HF_TOKEN", "HA_URL", "HA_TOKEN", "HERMES_URL", "HERMES_API_KEY"):
        assert required in keys


def test_catalog_entries_have_fields():
    for c in creds.KNOWN_CREDENTIALS:
        assert c.key and c.label and c.purpose


def test_known_keys_returns_set():
    assert isinstance(creds.known_keys(), set)


# ---- read_env_file ------------------------------------------------------


def test_read_missing_file_returns_empty(tmp_path):
    assert creds.read_env_file(tmp_path / "no.env") == {}


def test_read_strips_quotes(tmp_path):
    p = tmp_path / ".env"
    p.write_text('A="hello"\nB=\'world\'\nC=naked\n')
    out = creds.read_env_file(p)
    assert out == {"A": "hello", "B": "world", "C": "naked"}


def test_read_ignores_comments_blank_lines(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# leading comment\n\nA=1\n   # indented comment\nB=2\n")
    assert creds.read_env_file(p) == {"A": "1", "B": "2"}


# ---- write_env_file -----------------------------------------------------


def test_write_creates_file(tmp_path):
    p = tmp_path / ".env"
    creds.write_env_file({"FOO": "bar"}, path=p)
    assert p.exists()
    assert 'FOO="bar"' in p.read_text()


def test_write_preserves_existing_lines_and_comments(tmp_path):
    p = tmp_path / ".env"
    p.write_text("# header comment\nKEEP=stay\nFOO=old\n")
    creds.write_env_file({"FOO": "new"}, path=p)
    text = p.read_text()
    assert "# header comment" in text
    assert "KEEP=stay" in text
    assert 'FOO="new"' in text
    assert "FOO=old" not in text


def test_write_appends_new_keys_at_end(tmp_path):
    p = tmp_path / ".env"
    p.write_text("FOO=1\n")
    creds.write_env_file({"BAR": "2"}, path=p)
    lines = p.read_text().splitlines()
    assert lines[0] == "FOO=1"
    assert lines[-1] == 'BAR="2"'


def test_write_none_removes_key(tmp_path):
    p = tmp_path / ".env"
    p.write_text("FOO=1\nBAR=2\n")
    creds.write_env_file({"FOO": None}, path=p)
    assert "FOO" not in p.read_text()
    assert "BAR=2" in p.read_text()


def test_write_empty_string_writes_empty_value(tmp_path):
    p = tmp_path / ".env"
    creds.write_env_file({"FOO": ""}, path=p)
    assert "FOO=" in p.read_text()


def test_write_escapes_quotes_in_value(tmp_path):
    p = tmp_path / ".env"
    creds.write_env_file({"K": 'has "quotes"'}, path=p)
    text = p.read_text()
    assert "\\\"" in text  # escaped quote


@pytest.mark.parametrize("value", [
    r"plain",
    r"with a \ backslash",
    r"two \\ backslashes",
    r'with a " quote',
    r'mixed \" escape sequence',
    r'trailing backslash\\',
    r'\both " kinds \\ together "',
])
def test_round_trip_preserves_backslashes_and_quotes(tmp_path, value):
    """Wave 5 fix: write_env_file + read_env_file must be a lossless pair
    for values containing backslashes, quotes, and combinations thereof."""
    p = tmp_path / ".env"
    creds.write_env_file({"K": value}, path=p)
    out = creds.read_env_file(p)
    assert out["K"] == value, f"round-trip corrupted value: wrote {value!r}, read {out['K']!r}"


def test_write_sets_file_mode_0600(tmp_path):
    p = tmp_path / ".env"
    creds.write_env_file({"FOO": "bar"}, path=p)
    mode = p.stat().st_mode & 0o777
    assert mode == 0o600


# ---- list_credentials ---------------------------------------------------


def test_list_credentials_reports_unset(monkeypatch, tmp_path):
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    rows = creds.list_credentials(env_file=tmp_path / "no.env")
    assert all(not r.set for r in rows)
    assert all(r.preview == "(unset)" for r in rows)


def test_list_credentials_redacts_sensitive(monkeypatch, tmp_path):
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    monkeypatch.setenv("HF_TOKEN", "hf_secret_value_32_chars_long____")
    rows = {r.spec.key: r for r in creds.list_credentials(env_file=tmp_path / "no.env")}
    assert rows["HF_TOKEN"].set is True
    assert "hf_secret" not in rows["HF_TOKEN"].preview
    assert "chars" in rows["HF_TOKEN"].preview


def test_list_credentials_shows_nonsensitive(monkeypatch, tmp_path):
    monkeypatch.setenv("HA_URL", "http://10.0.0.111:8123")
    rows = {r.spec.key: r for r in creds.list_credentials(env_file=tmp_path / "no.env")}
    assert rows["HA_URL"].preview == "http://10.0.0.111:8123"


def test_list_credentials_reads_from_file_when_not_in_env(monkeypatch, tmp_path):
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    env = tmp_path / ".env"
    env.write_text('HA_URL="http://from-file"\n')
    rows = {r.spec.key: r for r in creds.list_credentials(env_file=env)}
    assert rows["HA_URL"].set is True
    assert rows["HA_URL"].preview == "http://from-file"


# ---- WebUI routes -------------------------------------------------------


@pytest.fixture
def client():
    from fastapi.testclient import TestClient
    from reachy_subconscious_expression_app.webui import server
    return TestClient(server.app)


def test_credentials_tab_renders(client):
    r = client.get("/credentials")
    assert r.status_code == 200
    assert "HF_TOKEN" in r.text
    assert "HA_URL" in r.text


def test_set_known_key(client, monkeypatch, tmp_path):
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", tmp_path / ".env")
    r = client.post("/credentials/set", data={"key": "HF_TOKEN", "value": "test123"})
    body = r.json()
    assert body["ok"] is True
    assert body["changed"] == 1
    assert "test123" in (tmp_path / ".env").read_text()


def test_set_unknown_key_400(client):
    r = client.post("/credentials/set", data={"key": "NOT_A_KNOWN_KEY", "value": "x"})
    assert r.status_code == 400
    assert "unknown credential" in r.json()["error"]


def test_clear_key_removes_from_file(client, monkeypatch, tmp_path):
    p = tmp_path / ".env"
    p.write_text('HF_TOKEN="existing"\n')
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    r = client.post("/credentials/clear", data={"key": "HF_TOKEN"})
    assert r.json()["removed"] is True
    assert "HF_TOKEN" not in p.read_text()


def test_clear_unknown_key_400(client):
    r = client.post("/credentials/clear", data={"key": "NOT_A_KNOWN_KEY"})
    assert r.status_code == 400


def test_write_rejects_value_with_newline(tmp_path):
    """Wave 22 fix: a newline in a value breaks .env parsing irreparably."""
    p = tmp_path / ".env"
    with pytest.raises(ValueError, match="newline"):
        creds.write_env_file({"FOO": "line1\nline2"}, path=p)


def test_write_rejects_value_with_carriage_return(tmp_path):
    p = tmp_path / ".env"
    with pytest.raises(ValueError, match="newline"):
        creds.write_env_file({"FOO": "line1\rline2"}, path=p)


def test_set_route_400_on_value_with_newline(client, monkeypatch, tmp_path):
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", tmp_path / ".env")
    r = client.post("/credentials/set",
                    data={"key": "HF_TOKEN", "value": "line1\nline2"})
    assert r.status_code == 400
    assert "newline" in r.json()["error"]
