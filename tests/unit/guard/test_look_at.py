"""Open-vocab look-at locator — offline, no YOLO download, no robot."""

from __future__ import annotations

import numpy as np

from reachy_subconscious_expression_app.core import feature_budget
from reachy_subconscious_expression_app.guard import look_at as look_mod
from reachy_subconscious_expression_app.guard.look_at import (
    LocateHit,
    SEEK_DOWN_DEG,
    _class_name,
    coco_class_for,
    horiz_offset,
    is_person_query,
    locate_in_frame,
    normalize_query,
    seek_enabled,
    seek_plan,
    unload_world_model,
    world_prompts,
    world_ready,
)
from reachy_subconscious_expression_app.guard.vision import Detection


def _frame(w=640, h=480):
    return np.zeros((h, w, 3), dtype=np.uint8)


def test_normalize_and_person_query():
    assert normalize_query("  Robot   Tank ") == "robot tank"
    assert is_person_query("person")
    assert is_person_query("a face")
    assert is_person_query("people")
    assert not is_person_query("robot tank")
    assert not is_person_query("")


def test_coco_alias_and_not_tank():
    assert coco_class_for("dog") == "dog"
    assert coco_class_for("phone") == "cell phone"
    assert coco_class_for("robot tank") is None
    assert coco_class_for("tank") is None


def test_world_prompts_include_tank_paraphrases():
    p = world_prompts("robot tank")
    assert p[0] == "robot tank"
    assert "tank" in p
    assert "toy tank" in p
    assert "toy" in p
    assert "robot" in p


def test_locate_person_uses_injected_detector():
    class _Det:
        def detect(self, frame, *, deep_scan=False):
            return [Detection("person", 0.9, (100, 80, 40, 60), "yolo")]

    hit = locate_in_frame(
        _frame(), "person", detector=_Det(), world_infer=lambda f, q: [],
        vision_locate=False,
    )
    assert isinstance(hit, LocateHit)
    assert hit.label == "person"
    assert hit.bbox == (100, 80, 40, 60)


def test_locate_free_text_uses_world_infer():
    def world(frame, query):
        assert query == "robot tank"
        return [Detection("tank", 0.4, (200, 120, 80, 50), "yolo")]

    hit = locate_in_frame(
        _frame(), "robot tank", detector=None, world_infer=world,
        vision_locate=False,
    )
    assert hit is not None
    assert hit.label == "tank"
    assert hit.bbox[2] == 80


def test_locate_miss_is_none():
    hit = locate_in_frame(
        _frame(), "robot tank",
        detector=None, world_infer=lambda f, q: [], vision_locate=False,
    )
    assert hit is None


def test_locate_empty_query_and_empty_frame():
    assert locate_in_frame(_frame(), "", world_infer=lambda f, q: []) is None
    assert locate_in_frame(np.zeros((0, 0, 3), dtype=np.uint8), "tank") is None


def test_class_name_accepts_dict_or_list():
    """World set_classes() makes result.names a list; .get would throw."""
    assert _class_name({0: "ceiling fan"}, 0) == "ceiling fan"
    assert _class_name(["fan", "lamp"], 0) == "fan"
    assert _class_name(["fan"], 3) == "3"
    assert _class_name(None, 0) == "0"


def test_horiz_offset_center_and_edges():
    assert abs(horiz_offset(320, 640)) < 1e-9
    assert horiz_offset(0, 640) == -0.5
    assert horiz_offset(640, 640) == 0.5


def test_seek_plan_looks_down_first_then_sweeps():
    plan = seek_plan(yaw_extent=0.6)
    assert plan[0]["yaw"] == 0.0
    assert plan[0]["pitch"] == SEEK_DOWN_DEG
    assert SEEK_DOWN_DEG > 0  # +pitch nods toward the carpet on this Mini
    yaws = [p["yaw"] for p in plan]
    assert max(yaws) == 0.6
    assert min(yaws) == -0.6
    # First half is the down pass (floor toy); last look returns to level centre.
    downs = [p for p in plan if p["pitch"] == SEEK_DOWN_DEG]
    assert len(downs) >= 5
    assert plan[-1] == {"yaw": 0.0, "pitch": "level"}


def test_seek_enabled_default_on(monkeypatch):
    monkeypatch.delenv("REACHY_LOOK_AT_SEEK", raising=False)
    assert seek_enabled() is True
    monkeypatch.setenv("REACHY_LOOK_AT_SEEK", "0")
    assert seek_enabled() is False
