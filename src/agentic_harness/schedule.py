"""Which tasks to start next. Plain functions, so that every rule is easy to test."""

from __future__ import annotations

from collections.abc import Collection

from .state import Task


def pick(
    tasks: list[Task], running: Collection[str], workers: int, free_mb: float, need_mb: float
) -> list[Task]:
    """The tasks to start now, in plan order. `running` holds the ids being built or merged."""
    raise NotImplementedError
