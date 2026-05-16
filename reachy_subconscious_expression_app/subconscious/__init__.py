"""Subconscious service — single owner of the motor handle.

Drains the desires queue, runs the state machine, executes motion plans
against the Reachy Mini SDK with limit clamping.
"""
