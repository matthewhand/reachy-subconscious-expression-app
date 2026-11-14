"""Reachy Mini subconscious-expression app.

Three-thread architecture: conscious (chat) + subconscious (body-control) +
guardian (lifecycle). See ~/reachy-boot/DESIGN.md for full design.
"""

__version__ = "0.0.2"

# Issue #54 — install the huggingface_hub LocalEntryNotFoundError compat alias
# before ANY reachy_mini / vendor conversation-app import: the vendor tool
# loader (move_head, dance, play_emotion) imports RecordedMoves at module load,
# which on hub 0.24.x raised ImportError and dropped those tools. Cheap
# (~75 ms, hub errors module only) and never fatal.
def _install_hf_hub_compat() -> None:
    try:
        from .expression.hf_hub_compat import ensure_local_entry_not_found
        ensure_local_entry_not_found()
    except Exception:  # pragma: no cover - best effort
        pass


_install_hf_hub_compat()
