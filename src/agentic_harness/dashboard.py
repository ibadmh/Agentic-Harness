"""A live, view-only page about runs, served to this machine only."""

from __future__ import annotations

from pathlib import Path


def serve(home: Path, port: int) -> int:
    """Serve until interrupted. Reads the run folders and changes nothing."""
    raise NotImplementedError
