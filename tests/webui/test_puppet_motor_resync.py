"""Puppet motor sliders resync desired from live on mode enter / pane open.

Source-inspection only — does not POST /wake or move motors.
"""

from pathlib import Path

JS = Path("reachy_subconscious_expression_app/webui/static/glance_mode.js")
HTML = Path("reachy_subconscious_expression_app/webui/templates/glance.html")


def test_puppet_resync_copies_live_into_desired_without_nudge():
    js = JS.read_text(encoding="utf-8")
    html = HTML.read_text(encoding="utf-8")

    assert "resyncDesiredFromLive()" in js
    assert "resyncPuppetMotors()" in js
    fn = js[js.find("resyncDesiredFromLive"): js.find("async resyncPuppetMotors")]
    assert "this._desiredLock = {}" in fn
    assert "this.cmdAngles = next" in fn
    assert "_fetch('/control/nudge'" not in fn
    assert "/wake" not in fn
    motors = js[js.find("async resyncPuppetMotors"): js.find("connectJointsWs")]
    assert "this.loadPose()" in motors
    assert "this.resyncDesiredFromLive()" in motors
    assert "_fetch('/control/nudge'" not in motors

    apply_mode = js[js.find("applyMode(m, pin)"): js.find("// ---- Sleep wake-word pad")]
    assert "this.resyncPuppetMotors()" in apply_mode
    assert "m === 'sleep'" in apply_mode
    assert "m === 'active'" in apply_mode
    assert "m === 'guard'" in apply_mode
    assert "if (!wasOpen) this.resyncPuppetMotors()" in apply_mode

    set_drawer = js[js.find("setPuppetDrawer"): js.find("nudgeJoints:")]
    assert "id === 'motors'" in set_drawer
    assert "this.resyncPuppetMotors()" in set_drawer

    toggle = js[js.find("togglePuppetTools()"): js.find("consequenceLine()")]
    assert "if (next) this.resyncPuppetMotors()" in toggle

    assert "fmtDesired(j.id)" in html
    assert "fmtLiveNow(j.id)" in html
    assert "puppet-nudge-slider-" in html
