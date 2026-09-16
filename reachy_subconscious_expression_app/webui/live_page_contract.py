"""live_page_contract.py — single source of truth for what makes a Live page "simple".

Per slug (incl. behavior): structural forbids, size limits, required monitoring markers
that must be present (read-only, not config), and per-slug forbids.
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import List, Dict

# Discovered once via rg/grep over tests/webui/ for references to each slug route/template.
# This is the work queue for atomic per-slug passes (template + ALL its tests).
# Do not touch a slug until you have rewritten its entire sibling cluster.
SLUG_SIBLING_TESTS: Dict[str, List[str]] = {
    "glance": [
        "tests/webui/test_3d_rendering.py",
        "tests/webui/test_webui.py",
        "tests/webui/test_main_view_swap.py",
    ],
    "overview": [
        "tests/webui/test_auth_tiers.py",
        "tests/webui/test_express_picker.py",
        "tests/webui/test_motors_tab.py",
        "tests/webui/test_quick_controls.py",
        "tests/webui/test_routing_board.py",
        "tests/webui/test_settings_page.py",
        "tests/webui/test_state_badges.py",
        "tests/webui/test_topbar_thumb.py",
        "tests/webui/test_webui.py",
    ],
    "signals": [
        "tests/webui/test_activations_timeline.py",
        "tests/webui/test_hud_2d.py",
        "tests/webui/test_live_panel.py",
        "tests/webui/test_mood_ui.py",
        "tests/webui/test_settings_page.py",
        "tests/webui/test_signals_quicknav.py",
        "tests/webui/test_topbar_thumb.py",
        "tests/webui/test_webui.py",
    ],
    # Guard tab retired — operator surface lives under Operating Mode Guard.
    "guard": [
        "tests/webui/test_guard_frame_ws.py",
        "tests/webui/test_webui.py",
        "tests/webui/test_topbar_thumb.py",
    ],
    # Motors tab retired — motor controls live under Operating Mode Puppet.
    "motors": [
        "tests/webui/test_motors_tab.py",
    ],
    "diary": ["tests/webui/test_settings_page.py", "tests/webui/test_webui.py"],
    "express": [
        "tests/webui/test_express_api.py",
        "tests/webui/test_express_picker.py",
        "tests/webui/test_notify_expression_routes.py",
        "tests/webui/test_primitives_endpoint.py",
        "tests/webui/test_routing_board.py",
        "tests/webui/test_settings_registry.py",
        "tests/webui/test_ux_audio_express.py",
    ],
    "behavior": [],
}

# Structural forbids moved here (pure, no name-based). Same as previous policy intent.
STRUCTURAL_FORBIDDEN: List[str] = [
    r'<form\b',
    r'<select\b',
    r'<textarea\b',
    r'<input\b(?![^>]*\btype=["\']?(?:button|hidden|range)["\']?)',
    r'x-model\s*=',
    r'/\*\s*config (deleted|fetch deleted)',
    r'// config (method )?deleted',
    r'fetch\([^)]*(?:/config|/integrations/config)',
    r'<!--',  # HTML comments are scaffolding/remnants (per strategist)
    # NOTE: script src blanket removed per strategy; only non-whitelisted external scripts forbidden below
]

# Per strategy: whitelist only the live monitoring scripts that must stay on simple pages.
ALLOWED_LIVE_SCRIPT_SRCS = ("robot_3d.js", "hud_2d.js", "glance_mode.js", "ambient_chart.js", "overlay_drag.js", "sensor_strip.js", "detect_overlay.js", "kiosk_swipe.js")

# Folded from verif-plan step-2: literal remnants and empty test-anchors (no alpine/jinja) are forbidden on live sources.
LIVE_REMNANT_STRINGS = ("personas-split", "Edit connectors", "config deleted")

# Per-slug contracts. Upgrade: data-wiring (real jinja/alpine bindings to passed
# context like routing/snap/personas) over pure marker scaffolding.
# required_template_patterns must match in the source (proves dynamic use of route data).
# Also rejects scaffolding: duplicate bare heading <div>text</div> blocks w/o binding/jinja.
CONTRACTS: Dict[str, dict] = {
    "glance": {
        # UX copy + tools pad (TTS, express, motors, guard stream) — still no
        # forms/selects/x-model; contenteditable TTS field is allowed.
        "max_lines": 1150,
        "max_xdata": 1,
        "required_template_patterns": [
            r'data-testid="glance-mode"',
            r'data-testid="mode-tabs"',
            r'data-testid="mode-sleep"',
            r'data-testid="mode-wake"',
            r'data-testid="mode-glance"',
            r'data-testid="mode-guard"',
            r'data-testid="mode-puppet"',
            r'data-testid="mode-watch"',
            r'data-testid="lifecycle-pad"',
            r'mode-tab--active',
            r'data-testid="mode-specifics"',
            r'data-testid="modes-schedule"',
            r'openSchedule|schedule-modal|/schedule',
            r'data-testid="topbar-wake-listen"|toggle-wakeword',
            r'data-testid="mode-status-strip"',
            r'modeStatusStrip|glance_mode\.js',
            r'mode-panel__blurb',
            r'data-testid="sleep-routing"',
            r'data-testid="panel-sleep"',
            r'wakeword_stt|ROUTING_SLEEP',
            # Sleep-panel wake-word operator pad (no navbar wake toggle)
            r'data-testid="sleep-wake-pad"',
            r'data-testid="sleep-wake-list"',
            r'data-testid="sleep-wake-save"',
            r'sleep-wake-route|wakeRouteShort|wakeActionWords',
            r'loadWakePad|wakeSave|/wake_words/armed',
            r'setWakeListening|/listening',
            r'data-testid="panel-guard"',
            r'data-testid="guard-recent-strip"',
            r'data-testid="guard-thumb-latest"',
            r'data-testid="guard-thumb-detection"',
            r'/guard/latest_capture',
            r'data-testid="guard-engaged-label"',
            r'data-testid="guard-gallery-caption"',
            r'data-testid="guard-notify-toggle"',
            r'/notify/expression',
            r'@click="pan\(',
            r'/guard/stream',
            r'data-testid="panel-active"',
            r'data-testid="active-routing"',
            r'expression_llm|ROUTING_ACTIVE',
            r'data-testid="active-persona"',
            r'data-testid="sleep-persona-current"',
            r'data-testid="persona-picker-modal"',
            r'data-testid="puppet-layout-viz"',
            r'data-testid="panel-puppet"',
            r'data-testid="puppet-routing"',
            r'ROUTING_PUPPET|routing-row-tts',
            r'data-testid="puppet-tts"',
            r'data-testid="puppet-tts-input"',
            r'data-testid="puppet-tts-play"',
            r'data-testid="puppet-tts-history"',
            r'replayTts|ttsHistory',
            r'playTts|/voice/preview|glance_mode\.js',
            r'data-testid="express-catalog"',
            r'fireStatusClass|syncFireFromWs',
            r'data-testid="puppet-motors"',
            r'data-testid="puppet-nudge"',
            r'puppet-nudge-slider|commitJoint',
            r'isDesiredPending|fmtDesired',
            r'data-testid="puppet-sim"',
            r'data-testid="simulate-wake-btn"',
            r'data-testid="simulate-text-btn"',
            r"selectMode\('sleep'\)",
            r'modeHighlight',
            r"selectMode\('guard'\)",
            r"selectMode\('puppet'\)",
            r'glance_mode\.js',
            r"/personas/select",
            r'data-testid="active-hangup"',
            # Live 3D Reachy Mini (moved from Settings → Signals)
            r'data-testid="reachy-3d"',
            r'id="reachy-3d"',
            r'robot_3d\.js',
            r'type="importmap"',
        ],
        # If the canvas id is present, the live 3d script must load (not a dead placeholder)
        "required_script_if_id": {"reachy-3d": "robot_3d.js"},
    },
    # Express tab removed — Puppet lives under Operating Mode; keep a stub
    # contract only if template still exists for partials (optional).
    # Overview tab retired — strip lives in base.html on every page.
    "overview": {
        "max_lines": 150,
        "max_xdata": 1,
        "required_template_patterns": [],
    },
    "signals": {
        "max_lines": 150,
        "max_xdata": 1,
        "required_template_patterns": [
            r'data-testid="signals-page"',
            r'Ambient noise|ambient',
            r'snap.*motor_controller|motor_controller',  # real snap binding for motor
            r'Auto-quiet history',
        ],
        # Live 3D moved to Operating Mode → Puppet (glance.html); keep Signals slim.
    },
    # Motors page retired (redirects to Puppet). Keep stub contract so legacy
    # template file, if present, is not gated as a live page.
    "motors": {
        "max_lines": 150,
        "max_xdata": 1,
        "required_template_patterns": [],
    },
    "express": {
        "max_lines": 160,
        "max_xdata": 1,
        "required_template_patterns": [
            r'Quick expressions',
            r'@click="play',
            r'href="/settings"',
            r'href="/animation_audio"',
            r'href="/voice"',
            r'data-testid="express-catalog"',
            r'data-testid="express-empty"',
            r'data-testid="express-deeplinks"',
            r'data-testid="express-kind-emotion"',
            r'data-testid="express-kind-dance"',
        ],
    },
    "diary": {
        "max_lines": 150,
        "max_xdata": 1,
        "required_template_patterns": [],
    },
    # Guard page retired (redirects to Operating Mode Guard panel).
    "guard": {
        "max_lines": 80,
        "max_xdata": 1,
        "required_template_patterns": [],
    },
    "behavior": {
        "max_lines": 20,
        "max_xdata": 0,
        "required_template_patterns": [],
    },
}

def _has_marker(text: str, marker: str) -> bool:
    return marker in text

def _has_pattern(text: str, pat: str) -> bool:
    return re.search(pat, text, re.IGNORECASE | re.MULTILINE) is not None

def _has_scaffolding_divs(text: str) -> bool:
    """Reject obvious scaffolding: bare <div>Label</div> or sec-* anchors that
    have no jinja/alpine binding to data. Stricter: flag sec-*/static headings
    even if they carry data-testid/id (they are test anchors, not monitoring).
    Only on source templates.
    """
    if not ("{% extends" in text or "{% block" in text or "{% for" in text):
        return False
    candidates = re.findall(
        r'<div([^>]*)>\s*([A-Za-z][A-Za-z0-9 _\-]{2,30})\s*</div>',
        text, re.IGNORECASE
    )
    static_count = 0
    for attrs, content in candidates:
        attrs = attrs or ""
        content = content.strip().lower()
        has_jinja = "{{" in content or "{%" in content or "{{" in attrs or "{%" in attrs
        has_alpine = bool(re.search(r'\bx-|\s@', attrs + " " + content, re.I))
        # flag sec-* anchors or pure static labels as scaffolding
        is_sec_anchor = 'id="sec-' in attrs.lower() or 'data-testid="sec-' in attrs.lower()
        is_static_label = not has_jinja and not has_alpine and len(content) > 2
        if is_sec_anchor or is_static_label:
            static_count += 1
    return static_count > 2  # strict: even a few bare sec- or static labels flag it

def check(slug: str, text: str) -> List[str]:
    """Return list of violation strings. Empty == compliant.
    Prefers data-wiring patterns (real use of passed context) over marker scaffolding.
    """
    if slug not in CONTRACTS:
        return [f"unknown slug {slug}"]
    c = CONTRACTS[slug]
    errs: List[str] = []
    # size (only for source templates)
    if "{% extends" in text or "{% block" in text:
        lines = len(text.splitlines())
        if lines > c["max_lines"]:
            errs.append(f"exceeds max_lines {c['max_lines']} (has {lines})")
        xdata_count = text.count("x-data=")
        if xdata_count > c["max_xdata"]:
            errs.append(f"exceeds max_xdata {c['max_xdata']} (has {xdata_count})")
    # structural forbids - always validated against the *shipped Live template source*
    # (rendered HTML includes base.html which legitimately has scripts and may have comments)
    src_for_forbid = text
    if not ("{% extends" in text or "{% block" in text):
        try:
            from pathlib import Path
            tmpl = Path(__file__).parent / "templates" / f"{slug}.html"
            if tmpl.exists():
                src_for_forbid = tmpl.read_text(encoding="utf-8")
        except Exception:
            pass
    for pat in STRUCTURAL_FORBIDDEN:
        if re.search(pat, src_for_forbid, re.IGNORECASE | re.MULTILINE):
            errs.append(f"forbidden structural: {pat}")
    # script src: only allowed live monitoring scripts permitted on Live sources (per strategist)
    script_matches = re.findall(r'<script[^>]+src=[\'"]?([^\'">]+)', src_for_forbid, re.IGNORECASE)
    for src in script_matches:
        if not any(allowed in src for allowed in ALLOWED_LIVE_SCRIPT_SRCS):
            errs.append("forbidden external script src (only live monitoring whitelisted)")
    # remnant strings
    for rem in LIVE_REMNANT_STRINGS:
        if rem in src_for_forbid:
            errs.append(f"forbidden live remnant string: {rem}")
    # empty test anchors (data-testid/id with no content or binding) — dead scaffolding (exclude functional/known live ids like ambient, reachy)
    empty_anchors = re.findall(r'<(span|div)[^>]*?(?:data-testid|id)=["\'](?![^"\']*(?:ambient|reachy|express|guard-recent|noise-class))[ ^"\']+["\'][^>]*?>\s*</\1>', src_for_forbid, re.IGNORECASE)
    if empty_anchors:
        errs.append("empty test-anchor scaffolding (no content or alpine/jinja wiring)")
    # data-wiring patterns MUST be proven in the shipped *source* template.
    # Always load the real .html file for pattern validation (so calling
    # check() with rendered HTML from tests still enforces the real jinja).
    pats = c.get("required_template_patterns", [])
    if pats:
        src_text = text
        if not ("{% extends" in text or "{% for" in text or "{% if" in text):
            try:
                from pathlib import Path
                tmpl = Path(__file__).parent / "templates" / f"{slug}.html"
                if tmpl.exists():
                    src_text = tmpl.read_text(encoding="utf-8")
            except Exception:
                pass
        # Companion static scripts (e.g. glance_mode.js) hold Alpine logic extracted
        # for max_lines headroom — include them when scoring data-wiring patterns.
        companions = ""
        try:
            from pathlib import Path
            static = Path(__file__).parent / "static"
            for name in ("glance_mode.js",):
                if slug == "glance" and (static / name).exists():
                    companions += "\n" + (static / name).read_text(encoding="utf-8")
            # Navbar-owned wake On/Off (no longer a glance floater).
            if slug == "glance":
                base = Path(__file__).parent / "templates" / "base.html"
                if base.exists():
                    companions += "\n" + base.read_text(encoding="utf-8")
        except Exception:
            pass
        wiring_src = src_text + companions
        for pat in pats:
            if not _has_pattern(wiring_src, pat):
                errs.append(f"missing required data-wiring pattern: {pat}")
    # per-slug required script if id present (e.g. glance reachy-3d requires robot_3d.js)
    # Also verify the JS actually contains init/execution code (not dead module)
    req = c.get("required_script_if_id", {})
    for id_val, script_name in req.items():
        if f'id="{id_val}"' in src_for_forbid or f"id='{id_val}'" in src_for_forbid:
            if script_name not in src_for_forbid:
                errs.append(f"missing required script {script_name} for id={id_val}")
            else:
                # load the actual shipped JS and require init markers (drives real code, no theater)
                try:
                    import pathlib
                    js_path = pathlib.Path(__file__).parent / "static" / script_name
                    if js_path.exists():
                        js = js_path.read_text(encoding="utf-8")
                        init_markers = ["URDFLoader", "BOOT_DELAY_MS", "requestRender", "connectWs", "overlayHideFirstFrame"]
                        if not any(m in js for m in init_markers):
                            errs.append(f"required script {script_name} lacks init code markers")
                    else:
                        errs.append(f"required script {script_name} not found on disk")
                except Exception as _e:
                    errs.append(f"could not verify init in {script_name}: {_e}")
    # legacy marker support (kept for compat during migration; prefer patterns above)
    for m in c.get("required_readonly_markers", []):
        if not _has_marker(text, m):
            errs.append(f"missing required monitoring marker: {m}")
    # Always check scaffolding on the actual source template for Live pages
    # (so tests passing rendered HTML still catch test-anchor scaffolding)
    src_to_check = text
    if "{% extends" not in text and "{% block" not in text:
        # try to load source for stricter check
        try:
            from pathlib import Path
            tmpl = Path(__file__).parent / "templates" / f"{slug}.html"
            if tmpl.exists():
                src_to_check = tmpl.read_text(encoding="utf-8")
        except Exception:
            pass
    if _has_scaffolding_divs(src_to_check):
        errs.append("scaffolding: bare static heading divs / sec-* anchors with no jinja/alpine binding (test scaffolding not allowed in live)")
    return errs
