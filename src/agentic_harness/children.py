"""Child runs: the harness calling itself to build one task in a copy of its own."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from .state import Task

if TYPE_CHECKING:
    from .engine import Engine


@dataclass
class Finished:
    """A child that has stopped. `state` is its run's status: finished or paused."""

    task_id: str
    folder: Path
    status: str
    note: str = ""


class Children:
    """The parent's side. Only the parent writes the parent's run.json."""

    def __init__(self, e: Engine):
        self.e = e

    def recover(self) -> None:
        """After a restart: take up the children that were cut off, or start them again."""
        raise NotImplementedError

    def start(self, task: Task, failure: str = "") -> None:
        """Start `agentic-harness child <run>/children/<task id>` from the parent's last commit.

        `failure` is what went wrong when this task's work was merged, if it was.
        """
        raise NotImplementedError

    def running(self) -> set[str]:
        raise NotImplementedError

    def wait(self) -> list[Finished]:
        """Block until a child stops or a few seconds pass. Also brings spending up to date."""
        raise NotImplementedError

    def stop(self) -> None:
        """Stop every child and leave its folder ready to continue."""
        raise NotImplementedError


def main(folder: Path) -> int:
    """The child's side: finish the one task in this folder."""
    raise NotImplementedError
