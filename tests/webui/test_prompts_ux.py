"""UX pass 2 — Prompts tab editing safety.

Covers:
  - GET /prompts/default returns the pristine stock text ALONGSIDE the
    current text (404 for unknown names)
  - the ``.stock.txt`` snapshots exist, are non-empty, and feed
    Prompt.default_text
  - page render carries the dirty-indicator / charcount / reset testids
  - reset-then-save round trip against a tmp-redirected prompt file
  - the existing save path is behaviourally unchanged (still writes the
    live file; the stock snapshot is never touched)
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from reachy_subconscious_expression_app.webui import server
from reachy_subconscious_expression_app.webui import state_source as src


@pytest.fixture
def client():
    return TestClient(server.app)


# ---- stock snapshots ------------------------------------------------------


def test_stock_snapshot_files_exist_and_are_nonempty():
    assert src.CHAT_PROMPT_STOCK_FILE.exists()
    assert src.EXPRESS_PROMPT_STOCK_FILE.exists()
    assert src.CHAT_PROMPT_STOCK_FILE.read_text().strip()
    assert src.EXPRESS_PROMPT_STOCK_FILE.read_text().strip()


def test_prompts_carry_default_text_from_stock_files():
    by_name = {p.name: p for p in src.prompts()}
    assert by_name["Chat prompt"].default_text == src.CHAT_PROMPT_STOCK_FILE.read_text()
    assert by_name["Express prompt"].default_text == src.EXPRESS_PROMPT_STOCK_FILE.read_text()


def test_missing_stock_file_degrades_to_empty_default(monkeypatch, tmp_path):
    monkeypatch.setattr(src, "CHAT_PROMPT_STOCK_FILE", tmp_path / "missing.txt")
    by_name = {p.name: p for p in src.prompts()}
    assert by_name["Chat prompt"].default_text == ""


# ---- GET /prompts/default -------------------------------------------------


def test_default_route_returns_default_alongside_current(client, monkeypatch, tmp_path):
    live = tmp_path / "chat.txt"
    live.write_text("edited locally")
    monkeypatch.setattr(src, "CHAT_PROMPT_FILE", live)
    r = client.get("/prompts/default", params={"name": "Chat prompt"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["name"] == "Chat prompt"
    assert body["current"] == "edited locally"
    assert body["default"] == src.CHAT_PROMPT_STOCK_FILE.read_text()
    assert body["default"] != body["current"]


def test_default_route_unknown_prompt_404(client):
    r = client.get("/prompts/default", params={"name": "Nope prompt"})
    assert r.status_code == 404
    assert r.json()["ok"] is False


# ---- page render ----------------------------------------------------------


def test_page_renders_editing_safety_testids(client):
    r = client.get("/prompts")
    assert r.status_code == 200
    for slug in ("chat-prompt", "express-prompt"):
        for kind in ("text", "charcount", "save", "reset", "dirty"):
            assert f'data-testid="prompt-{kind}-{slug}"' in r.text, (kind, slug)
    # dirty tracking + unload guard are wired
    assert "unsaved changes" in r.text
    assert "beforeunload" in r.text
    assert "/prompts/default" in r.text


# ---- reset-then-save round trip -------------------------------------------


def test_reset_then_save_round_trip(client, monkeypatch, tmp_path):
    """Operator flow: prompt was edited → fetch default → save it back.
    The live file ends up byte-identical to the stock snapshot."""
    live = tmp_path / "chat.txt"
    live.write_text("a long local edit that should be recoverable from")
    monkeypatch.setattr(src, "CHAT_PROMPT_FILE", live)

    d = client.get("/prompts/default", params={"name": "Chat prompt"}).json()
    assert d["ok"] is True

    r = client.post("/prompts/save",
                    data={"name": "Chat prompt", "text": d["default"]})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert live.read_text() == src.CHAT_PROMPT_STOCK_FILE.read_text()


def test_save_path_unchanged_and_never_touches_stock(client, monkeypatch, tmp_path):
    live = tmp_path / "chat.txt"
    live.write_text("original")
    monkeypatch.setattr(src, "CHAT_PROMPT_FILE", live)
    stock_before = src.CHAT_PROMPT_STOCK_FILE.read_text()

    r = client.post("/prompts/save",
                    data={"name": "Chat prompt", "text": "new contents"})
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert live.read_text() == "new contents"
    assert src.CHAT_PROMPT_STOCK_FILE.read_text() == stock_before
