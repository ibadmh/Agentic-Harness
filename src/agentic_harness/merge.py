"""The merge queue: a child's work joins the main line one task at a time, checked again."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .state import Task

if TYPE_CHECKING:
    from .engine import Engine


@dataclass
class Merged:
    ok: bool
    commit: str = ""
    problem: str = ""  # for the child: the conflict, or what the gate said about the merged code


def merge(e: Engine, task: Task, child: Path) -> Merged:
    """Merge a child's branch into the parent's, and keep it only if the gate passes."""
    raise NotImplementedError
