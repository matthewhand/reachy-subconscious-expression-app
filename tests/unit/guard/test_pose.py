"""guard.pose — weights resolution + PoseEstimator with an injected loader."""

from __future__ import annotations

from reachy_subconscious_expression_app.core import feature_budget
from reachy_subconscious_expression_app.guard import pose


def test_no_weights_resolves_none(monkeypatch):
    # conftest empties _KNOWN_LOCATIONS and unsets the env var
    assert pose.resolve_pose_weights() is None


def test_env_weights_resolve(tmp_path, monkeypatch):
    w = tmp_path / "yolov8n-pose.pt"
    w.write_bytes(b"x")
    monkeypatch.setenv(pose.POSE_WEIGHTS_ENV, str(w))
    assert pose.resolve_pose_weights() == str(w.resolve())


def test_env_pointing_nowhere_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv(pose.POSE_WEIGHTS_ENV, str(tmp_path / "nope.pt"))
    assert pose.resolve_pose_weights() is None


def test_missing_weights_estimator_is_inert_and_never_loads():
    loads = []
    est = pose.PoseEstimator(loader=lambda w, s: loads.append(w))
    assert est.primary_keypoints(object()) is None
    assert loads == [] and est.loaded is False


def test_loads_once_and_infers(tmp_path):
    loads = []
    kps = [(1.0, 2.0, 0.9)] * 17

    def loader(weights, imgsz):
        loads.append((weights, imgsz))
        return lambda frame: kps

    est = pose.PoseEstimator(loader=loader, weights_resolver=lambda: "/w.pt", imgsz=224)
    assert est.primary_keypoints(object()) == kps
    assert est.primary_keypoints(object()) == kps
    assert loads == [("/w.pt", 224)]
    est.release()
    assert est.loaded is False


def test_none_frame_short_circuits():
    est = pose.PoseEstimator(loader=lambda w, s: (lambda f: 1 / 0),
                             weights_resolver=lambda: "/w.pt")
    assert est.primary_keypoints(None) is None
    assert est.loaded is False


def test_inference_error_returns_none():
    def bad(frame):
        raise RuntimeError("boom")

    est = pose.PoseEstimator(loader=lambda w, s: bad, weights_resolver=lambda: "/w.pt")
    assert est.primary_keypoints(object()) is None


def test_loader_failure_marks_failed_once():
    calls = []

    def loader(w, s):
        calls.append(w)
        raise RuntimeError("no torch")

    est = pose.PoseEstimator(loader=loader, weights_resolver=lambda: "/w.pt")
    assert est.primary_keypoints(object()) is None
    assert est.primary_keypoints(object()) is None
    assert calls == ["/w.pt"]


def test_respects_wakeword_ram_budget():
    feature_budget.reset()
    feature_budget.acquire(feature_budget.WAKEWORD)
    try:
        est = pose.PoseEstimator(loader=lambda w, s: (lambda f: []),
                                 weights_resolver=lambda: "/w.pt")
        assert est.primary_keypoints(object()) is None
        assert est.loaded is False
    finally:
        feature_budget.reset()


def test_statue_coexist_allows_load_alongside_wakeword():
    """Issue #48 Statue: the guardian lets the pose model run alongside the
    wake-word stack; clearing the flag restores the exclusive budget."""
    feature_budget.reset()
    feature_budget.acquire(feature_budget.WAKEWORD)
    try:
        pose.set_wakeword_coexist(True)
        est = pose.PoseEstimator(loader=lambda w, s: (lambda f: []),
                                 weights_resolver=lambda: "/w.pt")
        est.primary_keypoints(object())
        assert est.loaded is True
        pose.set_wakeword_coexist(False)
        assert pose._budget_allows() is False
    finally:
        pose.set_wakeword_coexist(False)
        feature_budget.reset()


def test_release_pose_model_shared(monkeypatch):
    est = pose.shared_estimator()
    assert pose.shared_estimator() is est
    est._infer = lambda f: None
    pose.release_pose_model()
    assert est.loaded is False
