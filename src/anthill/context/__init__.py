"""Diagnostic views. Resolve old projection imports only for legacy callers."""

from pathlib import Path

# Keep the original anthill.context.* module identities for replay and A/D.
__path__.append(str(Path(__file__).resolve().parents[1] / "legacy" / "context"))
