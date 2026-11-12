"""Issue #62 — the sleep lock is opt-in for voice, and a locked Reachy can be
released by voice from its own mic."""
from __future__ import annotations

import asyncio
import time

import pytest

from reachy_subconscious_expression_app.behaviours import sleep_lock
from reachy_subconscious_expression_app.conscious.conv_sleep_tool import (
    GoToSleepTool, _default_sleep_signal)
from reachy_subconscious_expression_app.core import live_contracts
from reachy_subconscious_expression_app.guardian import voice_release as vr
from reachy_subconscious_expression_app.subconscious.state_machine import State
from tests.unit.guardian.test_noise_to_statue_63 import _guardian
from tests.unit.guardian.test_sleep_lock import env  # noqa: F401
from tests.unit.guardian.test_unlocked_boot_59 import _RestingSvc


def _run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


# ---- the tool ----------------------------------------------------------------

def test_default_signal_writes_plain_sleep_verb(env):
    assert _default_sleep_signal("bye") is True
    verbs = live_contracts.drain_guardian_requests(live_contracts.guardian_request_file())
    assert verbs == [("sleep", "plain")]


def test_lock_signal_writes_lock_arg(env):
    assert _default_sleep_signal("bye", lock=True) is True
    verbs = live_contracts.drain_guardian_requests(live_contracts.guardian_request_file())
    assert verbs == [("sleep", "lock")]


def test_tool_lock_param_is_opt_in():
    calls = []
    tool = GoToSleepTool(sleep_signal=lambda r, lock=False: calls.append(lock) or True)
    assert _run(tool(None))["status"] == "sleeping"
    assert _run(tool(None, lock=True))["status"] == "sleeping_locked"
    assert _run(tool(None, lock=False))["status"] == "sleeping"
    assert calls == [False, True, False]
    assert "lock" in tool.spec()["parameters"]["properties"]


# ---- guardian verb handling --------------------------------------------------

@pytest.fixture
def explicit_sleep_lock(env, monkeypatch):
    """Exercise the opt-in voice lock outside the scheduled-lock policy."""
    monkeypatch.setenv("REACHY_SLEEP_LOCK_SCOPE", "explicit")
    return env


def test_plain_voice_sleep_does_not_lock_and_wake_word_wakes(explicit_sleep_lock, monkeypatch):
    g, hook, r, spawns = _guardian(explicit_sleep_lock, monkeypatch)
    g._handle_request_verb("sleep", "request", arg="plain")
    assert g.state.current == State.SLEEPING
    assert not sleep_lock.is_locked()
    g._on_wake_event("hey_luna", 0.9)
    assert g.state.current != State.SLEEPING and "start" in hook.events


def test_lock_verb_locks_and_wake_word_is_ignored(explicit_sleep_lock, monkeypatch):
    g, hook, r, spawns = _guardian(explicit_sleep_lock, monkeypatch)
    monkeypatch.setattr(g, "_begin_voice_release", lambda m: None)
    g._handle_request_verb("sleep", "request", arg="lock")
    assert sleep_lock.is_locked()
    g._on_wake_event("hey_luna", 0.9)
    assert g.state.current == State.SLEEPING and "start" not in hook.events


def test_webui_sleep_button_still_locks(explicit_sleep_lock, monkeypatch):
    g, *_ = _guardian(explicit_sleep_lock, monkeypatch)
    g._handle_request_verb("sleep", "request", arg=None)
    assert sleep_lock.is_locked()


def test_lock_verb_while_already_asleep_locks(explicit_sleep_lock, monkeypatch):
    g, *_ = _guardian(explicit_sleep_lock, monkeypatch)
    g._handle_request_verb("sleep", "request", arg="plain")
    assert not sleep_lock.is_locked()
    g._handle_request_verb("sleep", "request", arg="lock")
    assert sleep_lock.is_locked()


# ---- transcript classification ------------------------------------------------

@pytest.mark.parametrize("text,expect", [
    ("unlock sleep", vr.ACTION_UNLOCK),
    ("Okay Nabu, unlock sleep.", vr.ACTION_UNLOCK),
    ("please unlock the sleep lock", vr.ACTION_UNLOCK),
    ("release the lock", vr.ACTION_UNLOCK),
    ("un-lock sleep", vr.ACTION_UNLOCK),
    ("wake up for real", vr.ACTION_WAKE),
    ("Wake up for real, Reachy!", vr.ACTION_WAKE),
    ("wake up properly", vr.ACTION_WAKE),
    ("unlock sleep and wake up for real", vr.ACTION_WAKE),
    ("what time is it", None),
    ("good night", None),
    ("wake up", None),                  # plain "wake up" is not a release
    ("", None), (None, None),
])
def test_classify(text, expect):
    assert vr.classify(text) == expect


# ---- the listen window --------------------------------------------------------

def _pcm(level, n=480):
    import numpy as np
    return (np.full(n, int(level * 32768), dtype=np.int16)).tobytes()


class _T:
    def __init__(self): self.t = 0.0
    def __call__(self): return self.t


def test_window_ends_after_pause_following_speech_and_holds_audio_in_memory():
    clk = _T()
    w = vr.ReleaseWindow(max_s=7, silence_s=1.0, min_rms=0.01, clock=clk)
    for _ in range(20):                      # 0.6 s of speech
        clk.t += 0.03
        w.push(_pcm(0.1))
    assert not w._done.is_set()
    for _ in range(40):                      # then 1.2 s of silence
        clk.t += 0.03
        w.push(_pcm(0.0))
    assert w._done.is_set() and w.speech_seen
    audio = w.take_audio()
    assert len(audio) > 0 and w.take_audio() == b""   # ownership handed over


def test_window_caps_at_max_even_without_speech():
    clk = _T()
    w = vr.ReleaseWindow(max_s=2, silence_s=1.0, min_rms=0.01, clock=clk)
    for _ in range(100):
        clk.t += 0.03
        w.push(_pcm(0.0))
    assert w._done.is_set() and not w.speech_seen


# ---- end to end through the guardian --------------------------------------------

class _TapListener:
    def __init__(self):
        self.frame_tap = None

    def is_armed(self): return True
    def pause(self): pass
    def resume(self): pass
    def on_wake(self): pass
    def is_wake_locked(self): return False


def _locked_guardian(env, monkeypatch, transcript):
    g, hook, r, spawns = _guardian(env, monkeypatch)
    lst = _TapListener()
    g._listener = lst
    assert g.sleep(reason="request:request")
    assert sleep_lock.is_locked()
    monkeypatch.setattr(g, "_transcribe_release", lambda pcm: transcript)
    return g, hook, lst, spawns


def _feed(lst, clk=None):
    """Simulate speech then a pause arriving on the listener's frame tap."""
    for _ in range(25):
        lst.frame_tap(_pcm(0.1))
        time.sleep(0.002)
    for _ in range(200):
        tap = lst.frame_tap
        if tap is None:
            break
        tap(_pcm(0.0))
        time.sleep(0.005)


def _wait(cond, t=3.0):
    end = time.time() + t
    while time.time() < end and not cond():
        time.sleep(0.02)
    return cond()


def test_locked_wake_word_then_unlock_sleep_clears_lock_and_stays_asleep(
        env, monkeypatch):
    monkeypatch.setenv("REACHY_VOICE_RELEASE_SILENCE_S", "0.3")
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "okay nabu unlock sleep")
    g._on_wake_event("okay_nabu", 0.95)
    assert lst.frame_tap is not None
    _feed(lst)
    assert _wait(lambda: not sleep_lock.is_locked())
    assert g.state.current == State.SLEEPING          # stays asleep
    assert "start" not in hook.events and spawns == []   # no energise, no chat
    assert _wait(lambda: not g._release_busy.is_set())
    assert lst.frame_tap is None


def test_locked_wake_word_then_wake_up_for_real_wakes_into_chat(env, monkeypatch):
    monkeypatch.setenv("REACHY_VOICE_RELEASE_SILENCE_S", "0.3")
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "wake up for real")
    g._on_wake_event("okay_nabu", 0.95)
    _feed(lst)
    assert _wait(lambda: "start" in hook.events)
    assert g.state.current != State.SLEEPING and not sleep_lock.is_locked()


def test_locked_and_unrelated_speech_stays_locked(env, monkeypatch):
    monkeypatch.setenv("REACHY_VOICE_RELEASE_SILENCE_S", "0.3")
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "what's the weather")
    g._on_wake_event("okay_nabu", 0.95)
    _feed(lst)
    assert _wait(lambda: not g._release_busy.is_set())
    assert sleep_lock.is_locked() and g.state.current == State.SLEEPING


def test_silence_after_locked_wake_word_never_transcribes(env, monkeypatch):
    monkeypatch.setenv("REACHY_VOICE_RELEASE_MAX_S", "2")
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "unlock sleep")
    called = []
    monkeypatch.setattr(g, "_transcribe_release", lambda pcm: called.append(1) or "unlock sleep")
    g._on_wake_event("okay_nabu", 0.95)
    for _ in range(100):
        tap = lst.frame_tap
        if tap is None:
            break
        tap(_pcm(0.0))
        time.sleep(0.03)
    win_wait = _wait(lambda: not g._release_busy.is_set(), t=5.0)
    assert win_wait and called == [] and sleep_lock.is_locked()


def test_release_knob_off_keeps_old_ignore_behaviour(env, monkeypatch):
    monkeypatch.setenv("REACHY_VOICE_RELEASE", "off")
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "unlock sleep")
    g._on_wake_event("okay_nabu", 0.95)
    assert lst.frame_tap is None and sleep_lock.is_locked()


def test_only_one_window_at_a_time(env, monkeypatch):
    g, hook, lst, spawns = _locked_guardian(env, monkeypatch, "x")
    g._on_wake_event("okay_nabu", 0.95)
    first = lst.frame_tap
    g._on_wake_event("okay_computer", 0.95)
    assert lst.frame_tap == first
    g._release_busy.clear()
