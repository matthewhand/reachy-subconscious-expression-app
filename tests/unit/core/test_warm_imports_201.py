"""#201: pay the heavy import cost at guardian boot, not at the first chat.

Live evidence (2026-10-26, first chat after a guardian restart): the wake
mic lost 3350 ms of the wake pre-roll (gaps at +2.57 s 1641 ms, +4.84 s,
+7.33 s) while the conv app's modules imported, and again ~3 s when
``from ultralytics import YOLO`` pulled in torch ~40 s into the chat (201
"lag cap dropped ... speech backlog" lines). The second chat in the same
process lost 14 ms and logged no overflow. The capture device (dsnoop,
48 ms max latency) cannot absorb a GIL-holding import.
"""

import logging
import threading

from reachy_subconscious_expression_app.core import warm_imports as wi


def test_heavy_chat_and_vision_modules_are_listed():
    for m in ("reachy_mini_conversation_app.openai_realtime",
              "reachy_subconscious_expression_app.conscious.conv_manager",
              "reachy_subconscious_expression_app.conversation.pipecat_client",
              "aiortc", "torch", "ultralytics"):
        assert m in wi.WARM_MODULES


def test_warm_imports_each_module_and_logs_summary(caplog):
    seen = []
    caplog.set_level(logging.INFO)
    out = wi.warm(["a", "b"], importer=seen.append)
    assert seen == ["a", "b"]
    assert set(out) == {"a", "b"}
    assert any("warm imports" in r.getMessage() and "2/2" in r.getMessage()
               for r in caplog.records)


def test_failed_import_is_a_warning_and_the_rest_still_load(caplog):
    seen = []

    def imp(name):
        if name == "bad":
            raise ImportError("nope")
        seen.append(name)

    caplog.set_level(logging.INFO)
    out = wi.warm(["bad", "good"], importer=imp)
    assert seen == ["good"]
    assert out["bad"] is None
    warns = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert warns and "bad" in warns[0].getMessage()


def test_start_background_runs_on_a_daemon_thread():
    done = threading.Event()
    t = wi.start_background(["x"], importer=lambda n: done.set())
    t.join(2)
    assert done.is_set() and t.daemon and t.name == "warm-imports"


def test_instant_import_still_named_in_slowest_summary(caplog, monkeypatch):
    # Amazon Q on #201: a module that imports in 0.0 s must not vanish
    # from the summary ("slowest: none" while 1/1 loaded is a lie).
    monkeypatch.setattr(wi.time, "monotonic", lambda: 100.0)
    caplog.set_level(logging.INFO)
    wi.warm(["fastmod"], importer=lambda n: None)
    line = [r.getMessage() for r in caplog.records if "warm imports:" in r.getMessage()][-1]
    assert "1/1" in line and "fastmod 0.0s" in line


def test_ultralytics_model_classes_are_warmed_not_just_the_package():
    # #202: ``ultralytics`` loads its model classes lazily (module
    # ``__getattr__`` -> ``import_module("ultralytics.models")``), so warming
    # the bare package took 0.1 s and imported nothing heavy. The real import
    # then ran at the first chat-tracking tick: py-spy (run3p) caught 1433
    # samples (~29 s at 50 Hz) of ``from ultralytics import YOLO`` holding the
    # GIL mid-chat while the conversation loop starved.
    mods = list(wi.WARM_MODULES)
    assert "ultralytics.models" in mods
    assert mods.index("ultralytics.models") > mods.index("torch")
