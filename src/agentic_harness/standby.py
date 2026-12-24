"""Standby: while the file exists (a game is running), the harness starts nothing new."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path


class Standby:
    def __init__(self, file: Path | None, sleep: Callable[[float], None] = time.sleep):
        self.file = file
        self.sleep = sleep

    def active(self) -> bool:
        return self.file is not None and self.file.exists()

    def wait(self, tell: Callable[[str], None] = lambda _: None) -> None:
        if not self.active():
            return
        tell("standby")
        while self.active():
            self.sleep(5)
        tell("resumed")
