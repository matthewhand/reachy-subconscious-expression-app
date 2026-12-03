#!/usr/bin/env python3
"""Issue #300 — guide-aligned Playwright capture matrix.

Drives the existing synthetic WebUI fixture (same seeding + non-GET stubbing as
``tests/webui/test_workspace_ui_68.py``) across the AGENTS.md viewport matrix and
several tabs/states, writing one PNG per (tab, viewport, theme) plus an
``index.md`` that maps each capture to its tab + viewport + state.

PNGs are written OUTSIDE the repo (default ``/tmp/reachy-captures`` or
``--out DIR``); nothing large is committed. No robot, audio, mic or network egress
— every non-GET request is answered locally.

Usage:
    python3 scripts/capture_matrix_300.py [--out DIR]
"""

from __future__ import annotations

import argparse
import json
import socket
import threading
import time
from pathlib import Path

VIEWPORTS = [
    ("phone360", 360, 800, "phone"),
    ("phone390", 390, 844, "phone"),
    ("tablet_portrait", 768, 1024, "tablet-portrait"),
    ("tablet_landscape", 1024, 768, "tablet-landscape"),
    ("laptop", 1280, 720, "laptop"),
    ("desktop", 1920, 1080, "desktop"),
    ("ultrawide", 2560, 1080, "ultrawide"),
]

# (tab, query, expect-status-substring)
STATES = [
    ("talk", "", "Sleep"),
    ("state", "", "Sleep"),
    ("score", "", "Sleep"),
    ("lab", "", "Sleep"),
]


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def _seed(tmp: Path) -> None:
    now = time.time()
    files = {
        "REACHY_GUARDIAN_STATE_FILE": "g.json",
        "REACHY_GUARDIAN_REQUEST_FILE": "req.txt",
        "REACHY_WAKE_EVENT_HISTORY_FILE": "wake.jsonl",
        "REACHY_GUARDIAN_STATE_HISTORY_FILE": "gs.jsonl",
        "REACHY_TRANSCRIPT_FILE": "tr.jsonl",
        "REACHY_ACTIVITY_DIARY_FILE": "diary.jsonl",
        "REACHY_AMBIENT_NOISE_HISTORY_FILE": "amb.json",
        "REACHY_AMBIENT_NOISE_FILE": "amb-now.json",
        "REACHY_NOTIFICATIONS_FILE": "n.json",
        "REACHY_AUTO_QUIET_HISTORY_FILE": "aq.jsonl",
    }
    import os

    for env, name in files.items():
        os.environ[env] = str(tmp / name)
    os.environ["XDG_STATE_HOME"] = str(tmp / "xdg")
    (tmp / "g.json").write_text(json.dumps({
        "online": True, "pid": 1, "state": "SLEEPING", "wake_word_armed": True,
        "guard_mode_engaged": False, "sleep_locked": True, "motor_estop": False,
        "updated_at": now}))

    def rows(*r):
        return "".join(json.dumps(x) + "\n" for x in r)

    (tmp / "wake.jsonl").write_text(rows({"ts": now - 40, "model": "okay_nabu", "score": .9, "state": "SLEEPING"}))
    (tmp / "gs.jsonl").write_text(rows({"ts": now - 39, "from": "SLEEPING", "to": "IDLE", "reason": "wake"}))
    (tmp / "diary.jsonl").write_text(rows({"ts": now - 30, "primitive": "wave_back", "kind": "emotion"}))
    (tmp / "tr.jsonl").write_text(rows(
        {"ts": now - 35, "role": "user", "text": "hello reachy", "intent": "greeting", "primitives": ["nod"]},
        {"ts": now - 33, "role": "assistant", "text": "Hi! What can I do?"}))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Capture matrix (#300).")
    ap.add_argument("--out", default="/tmp/reachy-captures")
    args = ap.parse_args(argv)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    try:
        from playwright.sync_api import sync_playwright
        from uvicorn import Config, Server
    except Exception as exc:  # pragma: no cover
        print(f"error: missing dependency: {exc}")
        return 2

    from reachy_subconscious_expression_app.webui import server
    from reachy_subconscious_expression_app.core import live_contracts

    live_contracts.guardian_state_liveness = lambda snap, **kw: "online"

    import tempfile

    tmp = Path(tempfile.mkdtemp(prefix="reachy-cap-"))
    _seed(tmp)

    port = _free_port()
    srv = Server(Config(app=server.app, host="127.0.0.1", port=port, log_level="warning", loop="asyncio"))
    th = threading.Thread(target=srv.run, daemon=True)
    th.start()
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.1).close()
            break
        except OSError:
            time.sleep(0.1)
    base = f"http://127.0.0.1:{port}"

    index: list[dict] = []
    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            for name, w, h, cls in VIEWPORTS:
                for tab, qs, expect in STATES:
                    for theme in ("dark",):
                        ctx = browser.new_context(viewport={"width": w, "height": h})

                        def route(r):
                            if r.request.method != "GET":
                                r.fulfill(status=200, content_type="application/json", body='{"ok":true}')
                            else:
                                r.continue_()

                        ctx.route("**/*", route)
                        pg = ctx.new_page()
                        pg.goto(f"{base}/workspace?theme={theme}{qs}", wait_until="domcontentloaded")
                        pg.wait_for_function("window.WS && document.querySelector('.estop')")
                        pg.wait_for_timeout(500)
                        # Mask the camera area (no private imagery).
                        pg.add_style_tag(content=".camslot,.camimg{visibility:hidden!important}.camwrap{background:#111!important}")
                        fname = f"{tab}_{name}_{theme}.png"
                        pg.screenshot(path=str(out / fname))
                        index.append({"file": fname, "tab": tab, "viewport": f"{w}x{h}", "class": cls, "theme": theme, "state": expect})
                        ctx.close()
            # one light shot
            ctx = browser.new_context(viewport={"width": 1280, "height": 720})
            ctx.route("**/*", route)
            pg = ctx.new_page()
            pg.goto(f"{base}/workspace?theme=light", wait_until="domcontentloaded")
            pg.wait_for_function("window.WS && document.querySelector('.estop')")
            pg.wait_for_timeout(500)
            pg.add_style_tag(content=".camslot,.camimg{visibility:hidden!important}.camwrap{background:#111!important}")
            pg.screenshot(path=str(out / "talk_laptop_light.png"))
            index.append({"file": "talk_laptop_light.png", "tab": "talk", "viewport": "1280x720", "class": "laptop", "theme": "light", "state": "Sleep"})
            ctx.close()
            browser.close()
    finally:
        srv.should_exit = True
        th.join(timeout=3)

    lines = ["# Capture matrix (#300)", "", "| File | Tab | Viewport | Class | Theme | State |", "|---|---|---|---|---|---|"]
    for e in index:
        lines.append(f"| {e['file']} | {e['tab']} | {e['viewport']} | {e['class']} | {e['theme']} | {e['state']} |")
    (out / "index.md").write_text("\n".join(lines) + "\n")
    print(f"wrote {len(index)} captures + index.md to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())