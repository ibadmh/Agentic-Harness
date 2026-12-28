"""Running the project's own app, so that it can be used in a real browser."""

from __future__ import annotations

from .config import Config
from .state import Task


def wrap(cfg: Config, command: str) -> str:
    """The shell script that starts the app, waits for it, runs the command and stops the app."""
    raise NotImplementedError


def notes(cfg: Config, task: Task) -> str:
    """What a session is told about the app and the browser. Empty when there is no app."""
    return ""
