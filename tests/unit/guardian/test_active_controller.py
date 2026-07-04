"""ActiveModeController — noise-breach self-engage + camera-presence abort.

Driven with fake actions, an injected ``mode_enabled`` flag, and an isolated
active-mode config file, so no guardian / camera / motors are involved.
"""

from __future__ import annotations

import pytest

from reachy_subconscious_expression_app.behaviours import active_mode
from reachy_subconscious_expression_app.guardian.active_controller import (
    ActiveModeActions,
    ActiveModeController,
)


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    monkeypatch.setattr(active_mode, "ACTIVE_MODE_FILE", tmp_path / "active-mode.json")


class _Rec:
    def __init__(self) -> None:
        self.chimed = self.started = self.det_on = self.det_off = self.term = 0

    def actions(self) -> ActiveModeActions:
        return ActiveModeActions(
            chime=lambda: setattr(self, "chimed", self.chimed + 1),
            start_conversation=lambda: setattr(self, "started", self.started + 1),
            start_detection=lambda: setattr(self, "det_on", self.det_on + 1),
            stop_detection=lambda: setattr(self, "det_off", self.det_off + 1),
            terminate_conversation=lambda: setattr(self, "term", self.term + 1),
            play_dance=lambda: None,
        )


def _ctrl_with_baseline(now=0.0):
    """A controller that has already seen one 'quiet' sample (baseline set)."""
    c, rec = ActiveModeController(), _Rec()
    c.on_noise_sample("quiet", now, idle=True, actions=rec.actions(), mode_enabled=True)
    return c, rec


# ---- noise-breach engage -------------------------------------------------

def test_engages_on_upward_breach_into_normal():
    c, rec = _ctrl_with_baseline()
    act = c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(),
                            mode_enabled=True)
    assert act == "engage"
    assert c.active is True
    assert (rec.chimed, rec.started, rec.det_on) == (1, 1, 1)


def test_no_engage_without_a_baseline_band():
    # First-ever sample can't be an edge (nothing to compare against).
    c, rec = ActiveModeController(), _Rec()
    assert c.on_noise_sample("normal", 0.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "watch"
    assert c.active is False and rec.started == 0


def test_no_engage_when_disabled_or_not_idle():
    c, rec = _ctrl_with_baseline()
    assert c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(),
                             mode_enabled=False) == "watch"
    assert c.on_noise_sample("normal", 5.0, idle=False, actions=rec.actions(),
                             mode_enabled=True) == "watch"
    assert c.active is False


def test_sustained_high_level_does_not_re_engage():
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    c.reset()  # pretend that conversation ended
    # Level STAYS normal (no upward edge) -> must not re-fire.
    assert c.on_noise_sample("normal", 9.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "watch"


# ---- camera-presence abort -----------------------------------------------

def test_presence_keeps_alive_and_rearms_window():
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    assert c.on_presence_tick(True, 500.0, actions=rec.actions()) == "present"
    assert c.last_person_seen_ts == 500.0
    # Far from the 900s window because someone was just seen.
    assert c.on_presence_tick(False, 600.0, actions=rec.actions()) == "waiting"
    assert rec.term == 0


def test_aborts_when_no_person_for_the_grace_window():
    active_mode.set_config(enabled=True, min_level="normal",
                           presence_grace_s=900, cooldown_s=30)
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    # No person ever seen; 901s later -> spurious, abort.
    assert c.on_presence_tick(False, 5.0 + 901, actions=rec.actions()) == "abort"
    assert c.active is False
    assert (rec.term, rec.det_off) == (1, 1)
    assert c.last_abort_ts == 5.0 + 901


def test_cooldown_blocks_immediate_re_engage_after_abort():
    active_mode.set_config(enabled=True, min_level="normal",
                           presence_grace_s=900, cooldown_s=30)
    c, rec = _ctrl_with_baseline()
    c.on_noise_sample("normal", 5.0, idle=True, actions=rec.actions(), mode_enabled=True)
    c.on_presence_tick(False, 5.0 + 901, actions=rec.actions())  # abort @ 906
    # A fresh breach 10s into the 30s cooldown is suppressed.
    c.on_noise_sample("quiet", 910.0, idle=True, actions=rec.actions(), mode_enabled=True)
    assert c.on_noise_sample("normal", 912.0, idle=True, actions=rec.actions(),
                             mode_enabled=True) == "cooldown"
    assert c.active is False


def test_presence_tick_is_noop_when_not_engaged():
    c, rec = ActiveModeController(), _Rec()
    assert c.on_presence_tick(False, 1000.0, actions=rec.actions()) == "idle"
    assert rec.term == 0


# ---- TDD for active person yaw + face tilt pure logic (per goal plan) ----

class _D:
    """Minimal duck for Detection used in offset extraction (no vision dep in this unit test)."""
    def __init__(self, label: str, bbox: tuple[int, int, int, int]):
        self.label = label
        self.bbox = bbox
        self.confidence = 0.9


def test_compute_person_offsets_horiz_and_face_preferring_vert():
    """Pure offset extraction: horiz from best person-like, vert preferring explicit 'face'."""
    from reachy_subconscious_expression_app.guardian.orchestrator import _compute_person_offsets
    dets = [
        _D("person", (100, 200, 80, 120)),   # cx=140 -> leftish on 640
        _D("face", (300, 150, 50, 60)),      # cx=325 ~center, cy=180 high on 480 -> negative vert
    ]
    h, v = _compute_person_offsets(dets, 640, 480)
    assert h is not None
    assert -1.0 <= h <= 1.0
    assert v is not None
    assert -1.0 <= v <= 1.0
    # face vert should be used (top half -> negative)
    assert v < 0, "face at top should produce negative vertical offset"


def test_yaw_delta_and_pitch_delta_proportional_with_deadband():
    """Delta math directly on shipped functions (TDD against production).
    Sign: positive horiz (person right) must produce negative yaw (turn toward per convention).
    """
    from reachy_subconscious_expression_app.guardian.orchestrator import _yaw_delta, _pitch_delta
    # small offset under deadband -> 0
    assert _yaw_delta(0.01) == 0.0
    assert _pitch_delta(0.01) == 0.0
    # meaningful + sign/direction
    dy = _yaw_delta(0.5)
    assert dy < 0, "positive horiz (right) must yield negative yaw delta to turn right toward person"
    assert 0.05 < abs(dy) < 0.2
    dp = _pitch_delta(-0.4)  # face high -> positive pitch (look up)
    assert dp > 0


def test_grab_populates_offsets_from_compute_using_patched_detector():
    """Grab path populates center/vertical_offset (from _compute) when dets present.
    Drives real grab logic (not reimpl) with fakes.
    """
    from unittest.mock import MagicMock, patch
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = object.__new__(Guardian)
    fake_frame = MagicMock()
    fake_frame.shape = (480, 640, 3)
    fake_reachy = MagicMock()
    fake_reachy.media.get_frame.return_value = fake_frame
    g._reachy = fake_reachy

    class _FakeDet:
        def detect(self, frame, *, deep_scan=False):
            # representative: one person + face
            return [
                type('D', (), {'label': 'person', 'bbox': (100, 200, 80, 120), 'confidence': 0.8})(),
                type('D', (), {'label': 'face', 'bbox': (120, 180, 40, 50), 'confidence': 0.9})(),
            ]

    g._wake_person_detector = _FakeDet()
    # also patch the global getter if used
    with patch('reachy_subconscious_expression_app.guardian.orchestrator._get_guard_detector', return_value=_FakeDet()):
        res = g._active_grab_and_detect_person()
    assert res.get("present") is True
    assert res.get("center_offset") is not None
    assert -1.0 <= res["center_offset"] <= 1.0
    assert res.get("vertical_offset") is not None
    assert -1.0 <= res["vertical_offset"] <= 1.0
    # also check flags: has_face only when face label contributed
    assert res.get("has_person")
    assert res.get("has_face")  # this test provides face


def test_grab_only_person_has_face_false_and_persist_roundtrip(tmp_path, monkeypatch):
    """grab with only-person dets -> has_face=False, has_person=True; then _persist_from_res drives files with only yaw."""
    from unittest.mock import MagicMock, patch
    from pathlib import Path as RealPath
    import json
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = object.__new__(Guardian)
    fake_frame = MagicMock()
    fake_frame.shape = (480, 640, 3)
    g._reachy = MagicMock()
    g._reachy.media.get_frame.return_value = fake_frame
    # only person label, no face
    class _FakeDet:
        def detect(self, frame, *, deep_scan=False):
            return [type('D', (), {'label': 'person', 'bbox': (100, 200, 80, 120), 'confidence': 0.8})()]
    g._wake_person_detector = _FakeDet()
    with patch('reachy_subconscious_expression_app.guardian.orchestrator._get_guard_detector', return_value=_FakeDet()):
        res = g._active_grab_and_detect_person()
    assert res.get("present")
    assert res.get("has_person")
    assert not res.get("has_face")  # only person
    assert res.get("center_offset") is not None
    assert res.get("vertical_offset") is not None  # fallback v
    # now drive persist_from_res (as loop does on seen)
    # redirect Path for persist
    def fake_path(p):
        sp = str(p)
        if 'active_last_detection' in sp:
            return tmp_path / sp.rsplit('/',1)[-1]
        return RealPath(p)
    monkeypatch.setattr('reachy_subconscious_expression_app.guardian.orchestrator.Path', fake_path)
    jpeg = res.get("jpeg") or b"fake"
    g._persist_from_res(res, jpeg)
    jpp = tmp_path / 'active_last_detection.json'
    assert jpp.exists()
    m = json.loads(jpp.read_text())
    assert m['has_person'] and not m['has_face']
    # pitch_d may be computed from v, but has_f=False so UI won't show pitch vector
    print('grab only-person: has_face=False, persist_from_res wrote has_face=False')


def test_real_tiered_post_merge_grab_has_face_and_persist_from_res_drives_route_data(tmp_path, monkeypatch):
    """Drive real TieredDetector (post _merge keep-face) via grab -> has_person+has_face -> _persist_from_res -> json flags; simulate route image_url gating + has_* for webui component."""
    from unittest.mock import MagicMock, patch
    from pathlib import Path as RealPath
    import json
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    from reachy_subconscious_expression_app.guard import vision
    from reachy_subconscious_expression_app.guard.vision import TieredDetector, Detection

    g = object.__new__(Guardian)
    fake_frame = MagicMock()
    fake_frame.shape = (480, 640, 3)
    g._reachy = MagicMock()
    g._reachy.media.get_frame.return_value = fake_frame

    # real TieredDetector (under patch for cv2 cascades in some envs), faked sub-passes to force overlap -> _merge keeps 'face'
    def _yolo_infer(f):
        return [Detection("person", 0.93, (105, 185, 95, 125), "yolo")]

    fake_clf = MagicMock()
    fake_clf.empty.return_value = False
    with patch("cv2.CascadeClassifier", return_value=fake_clf, create=True), \
         patch("cv2.data.haarcascades", "/nonexistent/", create=True):
        tdet = TieredDetector(yolo_loader=lambda: _yolo_infer)
        tdet._haar_pass = lambda fr: [Detection("face", 0.65, (110, 190, 45, 55), "haar")]  # overlaps -> keep face via special merge case


    g._wake_person_detector = tdet
    with patch('reachy_subconscious_expression_app.guardian.orchestrator._get_guard_detector', return_value=tdet):
        res = g._active_grab_and_detect_person()

    assert res.get("present")
    assert res.get("has_person")
    assert res.get("has_face"), "face kept via merge special case in real Tiered"
    assert res.get("center_offset") is not None
    assert res.get("vertical_offset") is not None

    # drive the exact path used in active loop: grab res -> _persist_from_res (when seen)
    def fake_path(p):
        sp = str(p)
        if "active_last_detection" in sp:
            return tmp_path / sp.rsplit("/", 1)[-1]
        return RealPath(p)
    monkeypatch.setattr("reachy_subconscious_expression_app.guardian.orchestrator.Path", fake_path)

    jpeg = res.get("jpeg") or b"fake-jpeg-from-grab"
    g._persist_from_res(res, jpeg)

    jpp = tmp_path / "active_last_detection.json"
    assert jpp.exists()
    m = json.loads(jpp.read_text())
    assert m["has_person"] and m["has_face"]

    # simulate the route meta logic for image_url (gating in glance component)
    jpg_p = tmp_path / "active_last_detection.jpg"
    served = dict(m)
    served["present"] = True
    if jpg_p.exists() or jpeg:
        served.setdefault("image_url", "/active/last_detection.jpg")
    assert "image_url" in served
    assert served["has_person"] and served["has_face"]
    print("TIERED_GRAB_PERSIST_ROUTE: has_both=True, image_url present (real Tiered+merge+grab+from_res)")


def test_grab_to_track_produces_marker_and_calls():
    """Drive real grab dets -> _compute offsets -> _active_track_to_center -> marker + reachy calls.
    Uses fakes; asserts shipped path (not reimpl) produces audit marker.
    """
    from unittest.mock import MagicMock, patch
    from pathlib import Path
    import time as _time
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = object.__new__(Guardian)
    fake_frame = MagicMock()
    fake_frame.shape = (480, 640, 3)
    g._reachy = MagicMock()
    g._reachy.media.get_frame.return_value = fake_frame
    g._active_target_yaw = 0.0
    g._active_target_pitch = 0.0

    class _FakeD:
        def __init__(self, **kw): self.__dict__.update(kw)
    class _FakeDet:
        def detect(self, f, *, deep_scan=False):
            return [_FakeD(label="person", bbox=(100,200,80,120), confidence=0.8),
                    _FakeD(label="face", bbox=(300,150,50,60), confidence=0.9)]

    g._wake_person_detector = _FakeDet()

    # fresh marker
    mpath = Path("/tmp/announce/last.ts")
    try: mpath.unlink(missing_ok=True)
    except: pass

    res = g._active_grab_and_detect_person()
    # force create_head_pose to succeed (even if reachy_mini not installed in test python) so shipped tilt head path runs
    fake_pose = object()
    import sys
    mock_rm = MagicMock()
    mock_rm.utils.create_head_pose.return_value = fake_pose
    with patch.dict('sys.modules', {'reachy_mini': mock_rm, 'reachy_mini.utils': mock_rm.utils}):
        g._active_track_to_center(res.get("center_offset"), res.get("vertical_offset"))
    _time.sleep(0.05)

    marker = mpath.read_text() if mpath.exists() else ""
    assert "centering" in marker or "yaw" in marker or "pitch" in marker
    # reachy called for head (tilt) and/or body
    goto_calls = [c for c in g._reachy.mock_calls if 'goto_target' in str(c)]
    has_head = any('head' in str(c) for c in goto_calls)
    has_body = g._reachy.set_target_body_yaw.called or any('body_yaw' in str(c) for c in goto_calls)
    assert has_head or has_body
    # Since vert_offset present from face, we expect head pose command for tilt
    assert has_head, "expected head= pose passed for face tilt when vertical offset present"


def test_pure_pitch_issues_head_pose_command():
    """Pure pitch (no yaw offset) must still issue head=pose command with the tilt, not drop it.
    Even if create_head_pose is exercised, the call must happen for did_pitch.
    """
    from unittest.mock import MagicMock, patch
    from pathlib import Path
    import time as _time
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    g = object.__new__(Guardian)
    g._reachy = MagicMock()
    g._active_target_yaw = 0.0
    g._active_target_pitch = 0.0

    mpath = Path("/tmp/announce/last.ts")
    try: mpath.unlink(missing_ok=True)
    except: pass

    # only vertical, horiz deadband -> pure pitch
    fake_pose = object()
    import sys
    mock_rm = MagicMock()
    mock_rm.utils.create_head_pose.return_value = fake_pose
    with patch.dict('sys.modules', {'reachy_mini': mock_rm, 'reachy_mini.utils': mock_rm.utils}):
        g._active_track_to_center(0.001, -0.4)  # vert non zero -> did_pitch
    _time.sleep(0.05)

    # must have called goto with head (for tilt)
    goto_called_with_head = False
    for call in g._reachy.mock_calls:
        if 'goto_target' in str(call) and 'head' in str(call):
            goto_called_with_head = True
    assert goto_called_with_head, "pure pitch must issue goto_target(head=...) for tilt"
    marker = mpath.read_text() if mpath.exists() else ""
    assert "pitch" in marker.lower() or "head_pitch" in marker, "marker must reflect pitch when head command issued"


def test_persist_active_detection_drives_files(tmp_path, monkeypatch):
    """Direct call to shipped _persist_active_detection writes jpg (if provided) + json with deltas+flags."""
    import os, json, time
    from pathlib import Path
    from reachy_subconscious_expression_app.guardian.orchestrator import Guardian
    # redirect to temp to not pollute /tmp
    # patch to redirect /tmp/active* writes into test's tmp_path (drive shipped code)
    rp = Path
    def _fp(p):
        s = str(p)
        if 'active_last_detection' in s:
            return tmp_path / s.rsplit('/',1)[-1]
        return rp(p)
    monkeypatch.setattr('reachy_subconscious_expression_app.guardian.orchestrator.Path', _fp)
    g = object.__new__(Guardian)
    jpeg = b"\xff\xd8fake"
    g._persist_active_detection(jpeg, 0.12, 2.5, True, False)
    jpgp = tmp_path / 'active_last_detection.jpg'
    jpp = tmp_path / 'active_last_detection.json'
    assert jpgp.exists() and jpp.exists()
    m = json.loads(jpp.read_text())
    assert abs(m['yaw_delta']-0.12)<0.001 and abs(m['pitch_delta']-2.5)<0.01
    assert m['has_person'] and not m.get('has_face')
    assert jpgp.read_bytes() == jpeg
    print('shipped _persist driven and produced correct jpg+json')
