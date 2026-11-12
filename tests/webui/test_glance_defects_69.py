"""Issue #69 — source-level guards for the /glance fixes (no browser needed)."""
from pathlib import Path
import re

STATIC = Path(__file__).resolve().parents[2] / "reachy_subconscious_expression_app" / "webui"


def test_capture_post_only_follows_an_explicit_tap():
    js = (STATIC / "static" / "robot_3d.js").read_text()
    calls = re.findall(r"requestLiveCapture\(([^)]*)\)", js)
    defs = [c for c in calls if "explicit" in c]            # the definition itself
    uses = [c for c in calls if "explicit" not in c]
    assert len(defs) == 1
    assert uses and all(c.strip() == "true" for c in uses), uses
    assert "if (explicit !== true) return;" in js
    # nothing on the load / poll path may reach it
    assert "turningOn" not in js


def test_overview_strip_defines_what_its_template_reads():
    html = (STATIC / "templates" / "_overview_strip.html").read_text()
    for name in ("runningAgents", "runningAgentsLabel", "runningAgentsTooltip"):
        assert re.search(rf"\b{name}\b\s*[:(]", html.split("<script>")[1]), name
