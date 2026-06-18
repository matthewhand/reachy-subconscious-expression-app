"""M16 — credentials catalog + .env writer tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from reachy_subconscious_expression_app.core import credentials as creds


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


def test_set_safe_custom_key_accepted(client, monkeypatch, tmp_path):
    """Custom safe keys (not in KNOWN_CREDENTIALS but passing is_safe_key)
    are accepted now — that's the whole point of the M16.1 generic editor."""
    p = tmp_path / ".env"
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    r = client.post("/credentials/set",
                    data={"key": "MY_CUSTOM_INTEGRATION_TOKEN", "value": "x"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert 'MY_CUSTOM_INTEGRATION_TOKEN="x"' in p.read_text()


def test_set_unsafe_key_rejected(client):
    """Keys failing the shape regex or hitting BLOCKED_KEYS are refused."""
    # blocklisted process-execution-hijack vector
    r = client.post("/credentials/set", data={"key": "PATH", "value": "x"})
    assert r.status_code == 400
    assert "unsafe credential key" in r.json()["error"]
    # bad shape (lowercase)
    r = client.post("/credentials/set", data={"key": "lowercase_key", "value": "x"})
    assert r.status_code == 400
    # bad shape (starts with digit)
    r = client.post("/credentials/set", data={"key": "1FOO", "value": "x"})
    assert r.status_code == 400
    # shell-internal prefix
    r = client.post("/credentials/set", data={"key": "BASH_ENV_OVERRIDE", "value": "x"})
    assert r.status_code == 400


def test_clear_key_removes_from_file(client, monkeypatch, tmp_path):
    p = tmp_path / ".env"
    p.write_text('HF_TOKEN="existing"\n')
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    r = client.post("/credentials/clear", data={"key": "HF_TOKEN"})
    assert r.json()["removed"] is True
    assert "HF_TOKEN" not in p.read_text()


def test_clear_unsafe_key_rejected(client):
    """Same shape gate on clear as on set."""
    r = client.post("/credentials/clear", data={"key": "PATH"})
    assert r.status_code == 400
    r = client.post("/credentials/clear", data={"key": "lowercase"})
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


# ---- M16.1: is_safe_key + BLOCKED_KEYS + custom-keys helpers ------------


def test_is_safe_key_accepts_normal_shapes():
    for k in ("HF_TOKEN", "MY_VAR", "_LEADING_UNDER_ALLOWED_BY_REGEX_BUT_BLOCKED_BY_PREFIX",
              "NETBOX_API_KEY", "PLEX_URL", "A", "A1"):
        result = creds.is_safe_key(k)
        # _LEADING_UNDER... starts with "_" → blocked by prefix rule
        expected = not k.startswith("_")
        assert result is expected, f"{k}: got {result}, expected {expected}"


def test_is_safe_key_rejects_bad_shapes():
    for k in ("", "1FOO", "lower", "with space", "with=equals", "with\nnewline",
              "FOO!BAR", "a.b", None, 42):
        assert creds.is_safe_key(k) is False, f"{k!r} should be unsafe"


def test_is_safe_key_rejects_blocklist():
    for k in ("PATH", "LD_PRELOAD", "LD_LIBRARY_PATH", "HOME", "SHELL",
              "PYTHONPATH", "TMPDIR"):
        assert creds.is_safe_key(k) is False, f"{k} should be blocked"


def test_is_safe_key_rejects_shell_internal_prefixes():
    for k in ("BASH_ENV", "BASH_VERSION", "ZSH_HISTFILE", "_FOO"):
        assert creds.is_safe_key(k) is False, f"{k} should be blocked"


def test_effective_blocklist_extends_via_env(monkeypatch):
    monkeypatch.setenv("REACHY_CREDENTIAL_BLOCKLIST", "MY_BAD_KEY,ANOTHER_ONE")
    assert "MY_BAD_KEY" in creds._effective_blocklist()
    assert "ANOTHER_ONE" in creds._effective_blocklist()
    # defaults still apply
    assert "PATH" in creds._effective_blocklist()


def test_list_custom_credentials_surfaces_unknown_safe_keys(monkeypatch, tmp_path):
    p = tmp_path / ".env"
    p.write_text(
        'HF_TOKEN="known"\n'
        'MY_INTEGRATION_TOKEN="custom1"\n'
        'NETBOX_API_KEY="custom2"\n'
    )
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    custom = creds.list_custom_credentials()
    keys = {c.spec.key for c in custom}
    assert keys == {"MY_INTEGRATION_TOKEN", "NETBOX_API_KEY"}
    # All custom rows are treated as sensitive (no spec hint to say otherwise)
    for c in custom:
        assert c.spec.sensitive is True
        assert c.preview == f"(set, {c.length} chars)"


def test_list_custom_credentials_skips_unsafe_keys(monkeypatch, tmp_path):
    """If a stray PATH= line somehow lands in .env (manual edit), we don't
    surface it on the UI — it'd be a foot-gun. The blocklist applies to
    DISPLAY as well as write."""
    p = tmp_path / ".env"
    p.write_text('PATH="/tmp/bad"\nMY_FINE_VAR="ok"\n')
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", p)
    custom = creds.list_custom_credentials()
    keys = {c.spec.key for c in custom}
    assert "PATH" not in keys
    assert "MY_FINE_VAR" in keys


def test_no_reveal_endpoint(client):
    """The Credentials surface is strictly write-only by policy. There is
    no /credentials/reveal route — verifying a key requires overwriting it,
    or going back to the original source."""
    r = client.get("/credentials/reveal?key=HF_TOKEN")
    assert r.status_code == 404, "reveal endpoint must not exist"


# ---- UX pass 2: status badges + summary chip -----------------------------


def _td(html: str, testid: str) -> str:
    """The markup between a data-testid anchor and its closing tag."""
    start = html.index(f'data-testid="{testid}"')
    return html[start:html.index("</td>", start)]


@pytest.fixture
def one_set_key(monkeypatch, tmp_path):
    """Hermetic credentials page: every known key unset except HA_URL,
    sourced from a tmp-redirected DEFAULT_ENV_FILE."""
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    env = tmp_path / ".env"
    env.write_text('HA_URL="http://from-file"\n')
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", env)
    return env


def test_page_renders_set_badge_for_configured_key(client, one_set_key):
    r = client.get("/credentials")
    assert r.status_code == 200
    cell = _td(r.text, "cred-status-HA_URL")
    assert 'badge on-device' in cell
    assert ">set</span>" in cell


def test_page_renders_unset_badge_for_unconfigured_key(client, one_set_key):
    r = client.get("/credentials")
    cell = _td(r.text, "cred-status-HF_TOKEN")
    assert ">unset</span>" in cell
    assert "on-device" not in cell


def test_page_summary_chip_counts_configured(client, one_set_key):
    r = client.get("/credentials")
    start = r.text.index('data-testid="credentials-summary-count"')
    chip = r.text[start:r.text.index("</span>", start)]
    assert f">1 of {len(creds.KNOWN_CREDENTIALS)} configured" in chip


def test_page_summary_chip_zero_state_is_not_green(client, monkeypatch, tmp_path):
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", tmp_path / "no.env")
    r = client.get("/credentials")
    start = r.text.index('data-testid="credentials-summary-count"')
    line = r.text[r.text.rindex("<span", 0, start):r.text.index("</span>", start)]
    assert f"0 of {len(creds.KNOWN_CREDENTIALS)} configured" in line
    assert "on-device" not in line


def test_page_never_contains_secret_value(client, monkeypatch, tmp_path):
    """Badges are presentation-only — the stored value must never reach the
    HTML, set or not, sensitive or not (write-only stance unchanged)."""
    for c in creds.KNOWN_CREDENTIALS:
        monkeypatch.delenv(c.key, raising=False)
    secret = "hf_SUPER_SECRET_badge_regression_canary"
    env = tmp_path / ".env"
    env.write_text(f'HF_TOKEN="{secret}"\n')
    monkeypatch.setattr(creds, "DEFAULT_ENV_FILE", env)
    r = client.get("/credentials")
    assert r.status_code == 200
    assert secret not in r.text
    cell = _td(r.text, "cred-status-HF_TOKEN")
    assert ">set</span>" in cell
    assert f"({len(secret)} chars)" in cell
