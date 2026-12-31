"""Standby: while the file exists (a game is running), everything is frozen."""

from __future__ import annotations

from pathlib import Path


class Standby:
    def __init__(self, file: Path | None):
        self.file = file

    def __call__(self) -> str:
        return "standby" if self.file is not None and self.file.exists() else ""
