"""#205: the emotion library is parsed once per process, not once per caller."""
import sys
import types

from reachy_subconscious_expression_app.expression import recorded_moves_cache as rmc


def test_one_load_shared_by_all_callers(monkeypatch):
    calls = []

    class FakeMoves:
        def __init__(self, ds):
            calls.append(ds)

        def list_moves(self):
            return []

    mod = types.ModuleType("reachy_mini.motion.recorded_move")
    mod.RecordedMoves = FakeMoves
    monkeypatch.setitem(sys.modules, "reachy_mini.motion.recorded_move", mod)
    monkeypatch.setattr(rmc, "_cache", {})
    a = rmc.get_recorded_moves("ds/x")
    b = rmc.get_recorded_moves("ds/x")
    assert a is b and calls == ["ds/x"]


def test_motion_executor_and_primitives_use_the_shared_cache():
    import inspect
    from reachy_subconscious_expression_app.expression import primitives
    from reachy_subconscious_expression_app.subconscious import motion_executor
    for m in (primitives, motion_executor):
        src = inspect.getsource(m)
        assert "get_recorded_moves(" in src
        assert "RecordedMoves(" not in src.replace("get_recorded_moves(", "")
