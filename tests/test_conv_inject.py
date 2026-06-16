"""M20 close-out — conv-inject inbox consumer (conscious/conv_inject.py).

Covers the full reader contract against a fake realtime session:

  * role:"system" line  -> conversation context item, NO response trigger
  * role:"user" line    -> context item + response trigger (vendor's
                           serialized ``_safe_response_create`` preferred,
                           plain ``response.create`` fallback)
  * Gemini-shaped handler -> ``session.send_realtime_input(text=…)``
  * malformed JSON / non-dict / empty-content lines skipped, reader survives
  * file absent at start and during the session
  * file truncated/rotated mid-session
  * reader starts at EOF — pre-existing lines are NOT replayed
  * no live target -> lines wait in the inbox, delivered on (re)connect
  * injection error -> logged + skipped, reader keeps going
  * conv-alive heartbeat stamped only while a live channel exists
  * burst cap, drain-truncate semantics, clean stop
  * handler-class wrap/restore + ConvManager wiring (fake seam)
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import types

from reachy_subconscious_expression_app.conscious import conv_inject
from reachy_subconscious_expression_app.conscious.conv_inject import (
    ConvInjectReader,
    HandlerCapture,
    inject_into_session,
    install_inject_reader,
    live_channel,
    remove_inject_reader,
    wrap_handler_class,
)

POLL_S = 0.03
# Generous patience: _wait_until returns the instant the predicate is true, so
# a large timeout costs nothing on success — it only keeps the 30ms-poll daemon
# tests from flaking when the Pi is saturated (full suite + parallel worker
# subprocesses + a gate all at once), which red-flagged the overnight gate.
WAIT_S = 10.0


# ---- fakes ----------------------------------------------------------------


class _FakeItemAPI:
    def __init__(self, record, fail=False):
        self._record = record
        self._fail = fail

    async def create(self, item=None, **kwargs):
        if self._fail:
            raise RuntimeError("boom: item.create failed")
        self._record.append(item)


class _FakeConnection:
    """OpenAI-shaped AsyncRealtimeConnection double."""

    def __init__(self, fail_items=False):
        self.items = []
        self.responses = 0
        self.conversation = types.SimpleNamespace(
            item=_FakeItemAPI(self.items, fail=fail_items))
        self.response = types.SimpleNamespace(create=self._response_create)

    async def _response_create(self, **kwargs):
        self.responses += 1


class _FakeOpenAIHandlerNoSafe:
    """Older-vendor shape: ``connection`` but no ``_safe_response_create``."""

    def __init__(self, connection=None):
        self.connection = connection

    async def start_up(self):
        return "started"


class _FakeOpenAIHandler(_FakeOpenAIHandlerNoSafe):
    """OpenAI-shaped handler: ``connection`` + ``_safe_response_create``."""

    def __init__(self, connection=None):
        super().__init__(connection)
        self.safe_responses = 0

    async def _safe_response_create(self, **kwargs):
        self.safe_responses += 1


class _FakeGeminiHandler:
    def __init__(self, session=None):
        self.session = session

    async def start_up(self):
        return "started"


class _FakeGeminiSession:
    def __init__(self):
        self.texts = []

    async def send_realtime_input(self, text=None, **kwargs):
        self.texts.append(text)


class _LoopThread:
    """A real asyncio loop on a side thread — the conv loop stand-in."""

    def __init__(self):
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever,
                                       daemon=True)
        self.thread.start()

    def close(self):
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=2)
        self.loop.close()


def _wait_until(pred, timeout=WAIT_S):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


def _capture_for(handler, loop_thread):
    """A HandlerCapture wired exactly like production: register + run the
    wrapped start_up on the loop so the loop is recorded."""
    cap = HandlerCapture()
    cap.register(handler)
    fut = asyncio.run_coroutine_threadsafe(handler.start_up(),
                                           loop_thread.loop)
    assert fut.result(timeout=WAIT_S) == "started"
    return cap


def _write_line(path, obj_or_raw):
    raw = (obj_or_raw if isinstance(obj_or_raw, str)
           else json.dumps(obj_or_raw))
    with path.open("a", encoding="utf-8") as f:
        f.write(raw + "\n")


# ---- inject_into_session --------------------------------------------------


def test_inject_system_creates_context_item_no_response():
    conn = _FakeConnection()
    h = _FakeOpenAIHandler(connection=conn)
    asyncio.run(inject_into_session(h, "system", "note from the agent"))
    assert conn.items == [{
        "type": "message",
        "role": "system",
        "content": [{"type": "input_text", "text": "note from the agent"}],
    }]
    assert h.safe_responses == 0
    assert conn.responses == 0


def test_inject_user_creates_item_and_triggers_safe_response():
    conn = _FakeConnection()
    h = _FakeOpenAIHandler(connection=conn)
    asyncio.run(inject_into_session(h, "user", "what time is it?"))
    assert conn.items[0]["role"] == "user"
    assert h.safe_responses == 1          # vendor serialized sender preferred
    assert conn.responses == 0


def test_inject_user_falls_back_to_plain_response_create():
    conn = _FakeConnection()
    h = _FakeOpenAIHandlerNoSafe(connection=conn)
    asyncio.run(inject_into_session(h, "user", "hello"))
    assert conn.responses == 1


def test_inject_gemini_uses_send_realtime_input():
    sess = _FakeGeminiSession()
    h = _FakeGeminiHandler(session=sess)
    asyncio.run(inject_into_session(h, "user", "hi there"))
    asyncio.run(inject_into_session(h, "system", "fyi"))
    assert sess.texts[0] == "hi there"
    assert sess.texts[1].endswith("fyi")
    assert sess.texts[1].startswith("[Context update")


def test_inject_raises_without_live_channel():
    h = _FakeOpenAIHandler(connection=None)
    try:
        asyncio.run(inject_into_session(h, "user", "x"))
        raised = False
    except RuntimeError:
        raised = True
    assert raised


def test_live_channel_resolution():
    conn = _FakeConnection()
    assert live_channel(_FakeOpenAIHandler(connection=conn)) is conn
    sess = _FakeGeminiSession()
    assert live_channel(_FakeGeminiHandler(session=sess)) is sess
    assert live_channel(_FakeOpenAIHandler(connection=None)) is None
    assert live_channel(object()) is None


# ---- reader: delivery -----------------------------------------------------


def test_reader_delivers_system_and_user_lines(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    alive = tmp_path / "alive"
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox, alive_path=alive,
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, {"role": "system", "content": "agent done",
                                "ts": time.time()})
            _write_line(inbox, {"role": "user", "content": "and respond",
                                "ts": time.time()})
            assert _wait_until(lambda: reader.delivered == 2)
            assert [i["role"] for i in conn.items] == ["system", "user"]
            assert h.safe_responses == 1  # only the user line fires a response
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_starts_at_eof_and_does_not_replay(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    _write_line(inbox, {"role": "user", "content": "OLD line — must not replay"})
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, {"role": "system", "content": "NEW line"})
            assert _wait_until(lambda: reader.delivered == 1)
            assert len(conn.items) == 1
            assert conn.items[0]["content"][0]["text"] == "NEW line"
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_skips_malformed_lines_and_continues(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, "{not json at all")
            _write_line(inbox, json.dumps(["a", "list"]))
            _write_line(inbox, {"role": "system"})  # no content
            _write_line(inbox, {"role": "system", "content": "good line"})
            assert _wait_until(lambda: reader.delivered == 1)
            assert reader.malformed == 3
            assert conn.items[0]["content"][0]["text"] == "good line"
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_captures_offset_synchronously_at_start(tmp_path):
    """Regression (overnight-gate flake under load): start() must capture the
    inbox offset BEFORE it returns, so a caller that writes immediately after
    start() is never raced by the worker thread's startup. The worker seeks to
    EOF at launch; under CPU saturation the freshly-spawned thread could be
    scheduled AFTER the test's writes and seek past them (delivered stayed 0)."""
    inbox = tmp_path / "inbox.jsonl"
    _write_line(inbox, {"role": "system", "content": "pre-start — must NOT replay"})
    size_before = inbox.stat().st_size
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        # Synchronous: offset is fixed the instant start() returns, with no
        # dependence on when the worker thread is first scheduled.
        assert reader._offset_captured is True
        assert reader._offset == size_before
        try:
            _write_line(inbox, {"role": "system", "content": "post-start — delivered"})
            assert _wait_until(lambda: reader.delivered == 1)
            assert conn.items[0]["content"][0]["text"] == "post-start — delivered"
            assert reader.malformed == 0          # pre-start line was not replayed
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_handles_absent_file_then_delivers(tmp_path):
    inbox = tmp_path / "inbox.jsonl"  # never created until mid-session
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            time.sleep(POLL_S * 4)  # several polls with no file: no crash
            assert reader.is_alive()
            _write_line(inbox, {"role": "system", "content": "born late"})
            assert _wait_until(lambda: reader.delivered == 1)
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_survives_truncate_rotate_mid_session(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    _write_line(inbox, {"role": "system", "content": "pre-existing"})
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, {"role": "system", "content": "one"})
            assert _wait_until(lambda: reader.delivered == 1)
            # rotate: replace the file wholesale (offset now > size)
            inbox.unlink()
            _write_line(inbox, {"role": "system", "content": "after rotate"})
            assert _wait_until(lambda: reader.delivered == 2)
            texts = [i["content"][0]["text"] for i in conn.items]
            assert texts == ["one", "after rotate"]
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_waits_for_live_target_then_delivers(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    lt = _LoopThread()
    try:
        h = _FakeOpenAIHandler(connection=None)  # not connected yet
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, {"role": "user", "content": "queued early"})
            time.sleep(POLL_S * 5)
            assert reader.delivered == 0
            assert inbox.read_text() != ""      # inbox untouched while down
            conn = _FakeConnection()
            h.connection = conn                  # session comes up
            assert _wait_until(lambda: reader.delivered == 1)
            assert conn.items[0]["content"][0]["text"] == "queued early"
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_logs_and_continues_on_injection_error(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    lt = _LoopThread()
    try:
        bad_conn = _FakeConnection(fail_items=True)
        h = _FakeOpenAIHandler(connection=bad_conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            _write_line(inbox, {"role": "system", "content": "will fail"})
            assert _wait_until(lambda: reader.errors == 1)
            assert reader.is_alive()
            good_conn = _FakeConnection()
            h.connection = good_conn
            _write_line(inbox, {"role": "system", "content": "recovers"})
            assert _wait_until(lambda: reader.delivered == 1)
            assert good_conn.items[0]["content"][0]["text"] == "recovers"
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_drains_inbox_and_caps_bursts(tmp_path, monkeypatch):
    monkeypatch.setattr(conv_inject, "MAX_BATCH_LINES", 5)
    inbox = tmp_path / "inbox.jsonl"
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=0.5)
        reader.start()
        try:
            # One atomic append of all 12 lines so a poll can't land between
            # writes and split the burst (timing-robust on a loaded Pi).
            batch = "".join(json.dumps({"role": "system", "content": f"n{i}"})
                            + "\n" for i in range(12))
            with inbox.open("a", encoding="utf-8") as f:
                f.write(batch)
            assert _wait_until(lambda: reader.delivered == 5)
            assert reader.dropped == 7
            texts = [i["content"][0]["text"] for i in conn.items]
            assert texts == [f"n{i}" for i in range(7, 12)]  # newest kept
            # consume semantics: the drained inbox is empty afterwards
            assert inbox.read_text() == ""
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_stamps_heartbeat_only_while_live(tmp_path):
    inbox = tmp_path / "inbox.jsonl"
    alive = tmp_path / "alive"
    lt = _LoopThread()
    try:
        h = _FakeOpenAIHandler(connection=None)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, path=inbox, alive_path=alive,
                                  poll_interval_s=POLL_S)
        reader.start()
        try:
            time.sleep(POLL_S * 5)
            assert not alive.exists()           # no live channel: no heartbeat
            h.connection = _FakeConnection()
            assert _wait_until(alive.exists)
        finally:
            reader.stop()
    finally:
        lt.close()


def test_reader_clean_stop_is_prompt(tmp_path):
    cap = HandlerCapture()
    reader = ConvInjectReader(cap, path=tmp_path / "inbox.jsonl",
                              alive_path=tmp_path / "alive",
                              poll_interval_s=0.5)
    reader.start()
    t0 = time.monotonic()
    reader.stop()
    assert not reader.is_alive()
    assert time.monotonic() - t0 < 2.0


def test_reader_lazy_default_paths_follow_monkeypatch(tmp_path, monkeypatch):
    """No explicit paths -> reader resolves completion_handler attrs lazily."""
    from reachy_subconscious_expression_app.agents import completion_handler as ch
    inbox = tmp_path / "lazy-inbox.jsonl"
    alive = tmp_path / "lazy-alive"
    monkeypatch.setattr(ch, "CONV_INJECT_FILE", inbox)
    monkeypatch.setattr(ch, "CONV_ALIVE_FILE", alive)
    lt = _LoopThread()
    try:
        conn = _FakeConnection()
        h = _FakeOpenAIHandler(connection=conn)
        cap = _capture_for(h, lt)
        reader = ConvInjectReader(cap, poll_interval_s=POLL_S)
        reader.start()
        try:
            ch._inject_into_live_conv("through the real writer", role="user")
            assert _wait_until(lambda: reader.delivered == 1)
            assert conn.items[0]["role"] == "user"
            assert _wait_until(alive.exists)
        finally:
            reader.stop()
    finally:
        lt.close()


# ---- capture + class wrap ---------------------------------------------------


def test_capture_target_requires_handler_loop_and_channel():
    cap = HandlerCapture()
    assert cap.target() is None
    h = _FakeOpenAIHandler(connection=None)
    cap.register(h)
    assert cap.target() is None                 # no loop yet
    lt = _LoopThread()
    try:
        fut = asyncio.run_coroutine_threadsafe(h.start_up(), lt.loop)
        fut.result(timeout=WAIT_S)
        assert cap.target() is None             # loop ok, channel down
        h.connection = _FakeConnection()
        handler, loop = cap.target()
        assert handler is h and loop is lt.loop
    finally:
        lt.close()
    assert cap.target() is None                 # closed loop -> no target


def test_wrap_handler_class_registers_instances_and_restores():
    built = []

    class FakeVendorHandler:
        def __init__(self, deps, gradio_mode=False, instance_path=None):
            self.deps = deps
            built.append(self)

        async def start_up(self):
            return "started"

    mod = types.SimpleNamespace(OpenaiRealtimeHandler=FakeVendorHandler)
    cap = HandlerCapture()
    token = wrap_handler_class(mod, "OpenaiRealtimeHandler", cap)
    assert token == (mod, "OpenaiRealtimeHandler", FakeVendorHandler)

    # conv's lazy `from mod import OpenaiRealtimeHandler` resolves the factory
    inst = mod.OpenaiRealtimeHandler("deps", gradio_mode=False)
    assert isinstance(inst, FakeVendorHandler)
    assert cap._handler is inst

    # idempotent double-wrap never nests
    token2 = wrap_handler_class(mod, "OpenaiRealtimeHandler", cap)
    assert token2[2] is FakeVendorHandler

    # restore through the public remover path
    remove_inject_reader((ConvInjectReader(cap), [token2]))
    assert mod.OpenaiRealtimeHandler is FakeVendorHandler


def test_wrap_handler_class_missing_attr_returns_none():
    cap = HandlerCapture()
    assert wrap_handler_class(types.SimpleNamespace(), "Nope", cap) is None


# ---- install / remove -------------------------------------------------------


def test_install_and_remove_full_cycle(tmp_path):
    class FakeVendorHandler:
        def __init__(self):
            self.connection = None

        async def start_up(self):
            return "started"

    mod = types.SimpleNamespace(OpenaiRealtimeHandler=FakeVendorHandler)
    token = install_inject_reader(
        [(mod, "OpenaiRealtimeHandler")],
        path=tmp_path / "inbox.jsonl",
        alive_path=tmp_path / "alive",
        poll_interval_s=POLL_S,
    )
    assert token is not None
    reader, wraps = token
    assert reader.is_alive()
    assert len(wraps) == 1
    assert mod.OpenaiRealtimeHandler is not FakeVendorHandler

    remove_inject_reader(token)
    assert not reader.is_alive()
    assert mod.OpenaiRealtimeHandler is FakeVendorHandler


def test_install_with_no_modules_is_inert_but_clean(tmp_path):
    token = install_inject_reader([], path=tmp_path / "inbox.jsonl",
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
    reader, wraps = token
    assert reader.is_alive() and wraps == []
    remove_inject_reader(token)
    assert not reader.is_alive()


def test_remove_is_safe_with_none():
    remove_inject_reader(None)  # must not raise


def test_end_to_end_via_wrapped_class(tmp_path):
    """The production shape: conv constructs the wrapped class, start_up runs
    on the conv loop, the connection comes up, a writer drops a user line."""
    class FakeVendorHandler:
        def __init__(self, deps):
            self.deps = deps
            self.connection = None

        async def start_up(self):
            self.connection = _FakeConnection()
            return "started"

    mod = types.SimpleNamespace(OpenaiRealtimeHandler=FakeVendorHandler)
    inbox = tmp_path / "inbox.jsonl"
    token = install_inject_reader([(mod, "OpenaiRealtimeHandler")],
                                  path=inbox,
                                  alive_path=tmp_path / "alive",
                                  poll_interval_s=POLL_S)
    lt = _LoopThread()
    try:
        handler = mod.OpenaiRealtimeHandler("deps")          # conv constructs
        fut = asyncio.run_coroutine_threadsafe(handler.start_up(), lt.loop)
        assert fut.result(timeout=WAIT_S) == "started"
        _write_line(inbox, {"role": "user", "content": "live round trip"})
        reader, _ = token
        assert _wait_until(lambda: reader.delivered == 1)
        assert handler.connection.items[0]["role"] == "user"
        assert handler.connection.responses == 1             # no _safe_… here
    finally:
        remove_inject_reader(token)
        lt.close()


# ---- ConvManager wiring -----------------------------------------------------


def test_conv_manager_installs_and_removes_reader(monkeypatch):
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.conscious import conv_manager as cm

    calls = []
    fake_modules = [("fake-module", "OpenaiRealtimeHandler")]
    monkeypatch.setattr(
        cm, "install_inject_reader",
        lambda mods, **kw: calls.append(("install", list(mods))) or "TOKEN")
    monkeypatch.setattr(
        cm, "remove_inject_reader",
        lambda tok: calls.append(("remove", tok)))

    moves = types.SimpleNamespace(MovementManager=MagicMock())
    hw = types.SimpleNamespace(HeadWobbler=MagicMock())

    def fake_conv_run(args, robot=None, app_stop_event=None,
                      settings_app=None, instance_path=None):
        calls.append(("conv_run",))

    robot = MagicMock()
    robot.client = MagicMock()
    robot.media = MagicMock()
    mgr = cm.ConvManager(reachy=robot, queue=MagicMock())
    mgr._load_conv = lambda: (fake_conv_run, moves, hw)
    mgr._load_handler_modules = lambda: fake_modules
    mgr.run()

    assert ("install", fake_modules) in calls
    assert ("remove", "TOKEN") in calls
    # install before conv_run, remove after
    assert calls.index(("install", fake_modules)) < calls.index(("conv_run",))
    assert calls.index(("conv_run",)) < calls.index(("remove", "TOKEN"))


def test_conv_manager_removes_reader_on_conv_exception(monkeypatch):
    from unittest.mock import MagicMock
    from reachy_subconscious_expression_app.conscious import conv_manager as cm

    removed = []
    monkeypatch.setattr(cm, "install_inject_reader", lambda mods, **kw: "TOK")
    monkeypatch.setattr(cm, "remove_inject_reader",
                        lambda tok: removed.append(tok))

    moves = types.SimpleNamespace(MovementManager=MagicMock())
    hw = types.SimpleNamespace(HeadWobbler=MagicMock())

    def boom(*a, **k):
        raise RuntimeError("conv blew up")

    robot = MagicMock()
    robot.client = MagicMock()
    robot.media = MagicMock()
    mgr = cm.ConvManager(reachy=robot)
    mgr._load_conv = lambda: (boom, moves, hw)
    mgr._load_handler_modules = lambda: []
    try:
        mgr.run()
    except RuntimeError:
        pass
    assert removed == ["TOK"]
