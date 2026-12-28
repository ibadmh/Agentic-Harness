"""How much the local model was used, from logs/scout.jsonl."""

from __future__ import annotations

from pathlib import Path


def show(folder: Path) -> int:
    """Print totals for a run. Returns the exit code."""
    raise NotImplementedError
