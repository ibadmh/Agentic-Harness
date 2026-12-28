"""Telling a person about a task that is stuck, once, with a reason."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .state import Task

if TYPE_CHECKING:
    from .engine import Engine


def stuck(e: Engine, task: Task) -> None:
    """A task was given up. Its `history` says what happened. This must never stop the run."""
