"""Core substrate — shared data structures + helpers with no domain logic:
desire schema, the desires queue, motor groups, tool helpers, capability map, and
credential resolution. Modules moved here in the 2026-06-16 restructure (S2);
old top-level paths keep working via alias shims for one deploy cycle. (The
file-backed contract layer — state_paths / live_contracts / motor_lock — is the
safety-critical trio and is moved separately under human review.)"""
