"""Acceptance tests: written before the code, committed alone, and protected afterwards."""

from __future__ import annotations

from typing import TYPE_CHECKING

from .context import task_packet
from .sessions import STR, ask, object_schema
from .state import Task

if TYPE_CHECKING:
    from .engine import Engine

TESTS_SCHEMA = object_schema(summary=STR)


def write_tests(e: Engine, task: Task, objection: str = "") -> str:
    """Have the tests written and commit them alone, before any code. Returns a problem."""
    problem = objection
    for n in range(2):
        prompt = task_packet("tests", e.cfg, e.run, e.repo, task, problem)
        name = f"{task.id}-tests-{'fix' if objection else n + 1}"
        answer = ask(e, "tester", prompt, TESTS_SCHEMA, name)
        changed = e.repo.stage()
        extra = [f for f in changed if f not in task.acceptance + task.borrowed]
        if extra:
            e.repo.unstage(extra)
        missing = [f for f in task.acceptance + task.borrowed if not (e.repo.work / f).is_file()]
        if answer.data is not None and not missing:
            e.repo.commit(f"{task.id}: acceptance tests\n\n{task.title}")
            task.tests_ready = True
            e.run.save()
            return ""
        e.repo.discard()
        problem = answer.problem or f"these files were not created: {', '.join(missing)}"
        if objection:
            break
    return problem


def restore(e: Engine, task: Task) -> tuple[list[str], set[str]]:
    """Put protected tests back. Returns what had been changed, and which of it is older tests.

    A task may change an older test only when its approved `files` name that test, for example
    because the review found the mistake in the test itself.
    """
    older = {p for t in e.run.state.tasks for p in t.acceptance} - set(task.acceptance)
    restored = e.repo.restore([*task.acceptance, *sorted(older - set(task.files))])
    return restored, set(restored) & older
