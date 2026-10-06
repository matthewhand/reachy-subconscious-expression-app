"""Live-ops file-backed contracts (M59) — assembled from _lc_parts.

The parts under ``_lc_parts/`` are the canonical source until collapsed back
into this file in a follow-up commit. Kept as package data so a fresh install
still imports.
"""
from __future__ import annotations

from pathlib import Path

_parts = Path(__file__).resolve().parent / "_lc_parts"
_n = int((_parts / "N").read_text().strip())
_src = "".join((_parts / f"part{i}.txt").read_text() for i in range(_n))
exec(compile(_src, str(Path(__file__).resolve()), "exec"), globals())
