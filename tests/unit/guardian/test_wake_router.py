"""WakeRouter — the wake-dispatch decision extracted from Guardian.

Pure routing: tested with an injected ``mode_for`` so no mode file / listener /
Guardian is needed.
"""

from __future__ import annotations

from reachy_subconscious_expression_app.wakewords import mode_map as wake_mode_map
from reachy_subconscious_expression_app.guardian.wake_router import (
    ROUTE_EXPRESSIVE_CHAT,
    ROUTE_GUARD,
    ROUTE_HA_ASSIST,
    ROUTE_HELP,
    WakeRouter,
)


def _router(mode_for=None) -> WakeRouter:
    return WakeRouter(help_model="okay_computer", guard_model="alexa",
                      mode_for=mode_for or (lambda m: wake_mode_map.MODE_EXPRESSIVE_CHAT))


# ---- action words win first ----------------------------------------------

def test_help_action_word_routes_help():
    # mode_for must NOT be consulted for an action word.
    def _boom(_m):
        raise AssertionError("mode_for should not be called for an action word")
    assert _router(mode_for=_boom).route("okay_computer") == ROUTE_HELP


def test_guard_action_word_routes_guard():
    def _boom(_m):
        raise AssertionError("mode_for should not be called for an action word")
    assert _router(mode_for=_boom).route("alexa") == ROUTE_GUARD


# ---- mode resolution for non-action words --------------------------------

def test_ha_assist_mode_routes_ha_assist():
    r = _router(mode_for=lambda m: wake_mode_map.MODE_HA_ASSIST)
    assert r.route("hey_home_assistant") == ROUTE_HA_ASSIST


def test_default_mode_routes_expressive_chat():
    r = _router(mode_for=lambda m: wake_mode_map.MODE_EXPRESSIVE_CHAT)
    assert r.route("okay_nabu") == ROUTE_EXPRESSIVE_CHAT


def test_mode_resolution_failure_falls_back_to_expressive_chat():
    def _raise(_m):
        raise RuntimeError("mode file unreadable")
    assert _router(mode_for=_raise).route("okay_nabu") == ROUTE_EXPRESSIVE_CHAT


def test_unknown_mode_value_routes_expressive_chat():
    # An out-of-vocabulary mode string is treated as the historical chat path,
    # never lost.
    r = _router(mode_for=lambda m: "some_future_mode")
    assert r.route("okay_nabu") == ROUTE_EXPRESSIVE_CHAT


def test_defaults_to_real_mode_for_when_not_injected():
    # Smoke: with no injected resolver it uses the live mode_map and still
    # classifies the action words without touching it.
    r = WakeRouter(help_model="okay_computer", guard_model="alexa")
    assert r.route("okay_computer") == ROUTE_HELP
    assert r.route("alexa") == ROUTE_GUARD
