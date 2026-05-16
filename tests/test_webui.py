"""Contract tests for the WebUI (M2). Pragmatic — covers route presence,
status code, and a few content expectations. Not template-pixel-perfect."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server, state_source as src


@pytest.fixture
def client():
    return TestClient(server.app)


def test_root_redirects_to_overview(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code in (307, 308)
    assert r.headers["location"] == "/overview"


@pytest.mark.parametrize("path", ["/overview", "/wake_words", "/backends", "/tools", "/prompts", "/signals"])
def test_all_six_tabs_render_html(client, path):
    r = client.get(path)
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "<html" in r.text
    # nav present
    assert 'href="/overview"' in r.text


def test_overview_contains_milestone_table_if_status_exists(client):
    r = client.get("/overview")
    assert r.status_code == 200
    assert "three threads" in r.text.lower()
    # M1.5 should be there given it's already in STATUS.md
    if src.STATUS_MD.exists():
        assert "M1.5" in r.text or "Motor smoke" in r.text


def test_wake_words_lists_at_least_the_default(client):
    r = client.get("/wake_words")
    assert r.status_code == 200
    if src.WAKEWORDS_DIR.exists():
        assert "okay_nabu" in r.text  # the default


def test_backends_marks_huggingface_as_default(client, monkeypatch):
    monkeypatch.delenv("BACKEND_PROVIDER", raising=False)
    r = client.get("/backends")
    assert r.status_code == 200
    assert "Hugging Face" in r.text
    # default selection marker
    assert "selected" in r.text


def test_tools_has_all_three_threads(client):
    r = client.get("/tools")
    assert r.status_code == 200
    for thread in ("CONSCIOUS", "SUBCONSCIOUS", "GUARDIAN"):
        assert thread in r.text


def test_tools_lists_key_signals(client):
    """The architecture is meaningless unless these specific tools show up."""
    r = client.get("/tools")
    for sig in ("desire_intent", "list_dances", "sleep", "drain_desires_queue",
                "watch_inactivity", "enter_sleeping", "set_head_tracking"):
        assert sig in r.text, f"missing tool in /tools: {sig}"


def test_prompts_shows_both_prompts(client):
    r = client.get("/prompts")
    assert r.status_code == 200
    assert "Chat prompt" in r.text
    assert "Express prompt" in r.text


def test_prompts_save_writes_file(client, tmp_path, monkeypatch):
    target = tmp_path / "chat.txt"
    target.write_text("original")

    # Redirect the chat prompt file to our tmp_path
    monkeypatch.setattr(src, "CHAT_PROMPT_FILE", target)

    r = client.post("/prompts/save", data={"name": "Chat prompt", "text": "new contents"})
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True
    assert target.read_text() == "new contents"


def test_signals_tab_renders(client):
    r = client.get("/signals")
    assert r.status_code == 200
    assert "current state" in r.text.lower() or "current_state" in r.text


def test_health_endpoint(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True


# --- state_source unit tests ---

def test_milestones_parser_yields_rows():
    rows = src.milestones_from_status()
    if not rows:
        pytest.skip("STATUS.md not present in this env")
    # We know M1 is ✅ and M1.5 is ✅ after the previous milestone
    ids = [m.id for m in rows]
    assert "M1" in ids
    statuses = {m.id: m.status for m in rows}
    assert statuses["M1"] == "✅"


def test_wake_words_includes_at_least_one_when_dir_exists():
    if not src.WAKEWORDS_DIR.exists():
        pytest.skip("HA-app ref clone not present")
    words = src.wake_words(selected_name="okay_nabu")
    names = [w.name for w in words]
    assert "okay_nabu" in names
    assert "stop" in names
    sel = [w for w in words if w.selected]
    assert len(sel) == 1
    assert sel[0].name == "okay_nabu"


def test_backends_count_and_default():
    bs = src.backends()
    assert len(bs) == 4
    sel = [b for b in bs if b.selected]
    assert len(sel) == 1


def test_tools_have_signature_and_badge():
    tools = src.tools_by_thread()
    for thread in ("conscious", "subconscious", "guardian"):
        assert thread in tools
        for t in tools[thread]:
            assert t.signature
            assert t.badge in ("🤖", "☁️", "🔀")
