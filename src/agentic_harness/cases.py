"""The test cases a design must list, and the rules for spreading them over tasks."""

from __future__ import annotations

from .state import Case, Task


class CaseError(ValueError):
    pass


def parse_cases(design: str) -> list[Case]:
    """Read the test case table of a design. Raises CaseError with a message for the person."""
    raise NotImplementedError


def check_cases(tasks: list[Task], cases: list[Case]) -> str:
    """What is wrong with how a plan spreads the cases, for the planner. Empty when it is fine."""
    raise NotImplementedError


def missing_ids(task: Task, tests: dict[str, str]) -> list[str]:
    """The ids of this task's cases that its test files (path -> text) never mention."""
    raise NotImplementedError
