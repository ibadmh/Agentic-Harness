"""One task from start to finish: tests, builds, retries, and giving up."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from . import alerts, deps, testing
from .context import task_packet
from .sessions import STR, ask, describe_failure, object_schema
from .state import DONE, NEEDS_HUMAN, RUNNING, Task

if TYPE_CHECKING:
    from .engine import Engine

BUILD_SCHEMA = object_schema(summary=STR, test_problem=STR)


def do_task(e: Engine, task: Task) -> None:
    e.standby.wait(e.run.event)
    task.status = RUNNING
    e.run.save()
    e.run.event("task", id=task.id, title=task.title)

    if not task.tests_ready:
        problem = testing.write_tests(e, task)
        if problem:
            return give_up(e, task, f"no usable acceptance tests: {problem}")

    failure, complaint = "", ""
    e.undone = set()
    # `attempts` is saved, so a restart does not hand out a fresh set of retries.
    while task.attempts <= e.cfg.retries:
        failure, complaint = attempt(e, task, "builder", failure)
        if not failure:
            return
        # One objection can be a misreading. After two, more tries would only cost money.
        disputed = complaint or e.undone
        if disputed and task.attempts > 1 and not task.tests_corrected:
            correct_tests(e, task, complaint, failure)
    failure, complaint = attempt(e, task, "escalation", failure)
    if failure:
        note = f"Test may be wrong: {complaint}\n" if complaint else ""
        give_up(e, task, note + failure)


def correct_tests(e: Engine, task: Task, complaint: str, failure: str) -> None:
    """The builder says a test contradicts the task. The tester may correct it, once.

    It can also be an older task's test, for example one that lists every field of an answer
    that this task has to add a field to.
    """
    task.tests_corrected = True
    older = {p for t in e.run.state.tasks for p in t.acceptance} - set(task.acceptance)
    task.borrowed = sorted(p for p in older if p in e.undone or PurePosixPath(p).name in complaint)
    task.borrowed_from = e.repo.head()
    e.run.save()
    e.run.event("tests_disputed", id=task.id, older=",".join(task.borrowed) or "none")
    why = complaint or "It changed older tests without saying why. The edits were undone."
    objection = f"The builder objects:\n{why}\n\n{failure}"
    if task.borrowed:
        objection = (
            f"These tests of finished tasks are in dispute: {', '.join(task.borrowed)}. You "
            "may edit them too, but only where they forbid something this task asks for. Keep "
            f"everything else they check.\n\n{objection}"
        )
    saved = e.repo.set_aside()
    testing.write_tests(e, task, objection)
    e.repo.bring_back(saved, keep=task.acceptance + task.borrowed)


def attempt(e: Engine, task: Task, role: str, failure: str) -> tuple[str, str]:
    """One build and check. Returns (failure, complaint about the tests); no failure = done.

    A failed attempt's files stay in place, so the next session can repair them.
    """
    label = f"{task.id}-{task.attempts + 1}-{role}"
    prompt = task_packet("build", e.cfg, e.run, e.repo, task, failure)
    answer = ask(e, role, prompt, BUILD_SCHEMA, label)
    task.attempts += 1
    e.run.save()
    complaint = str((answer.data or {}).get("test_problem", "")).strip()
    if complaint.lower().rstrip(".") in {"none", "n/a", "no"}:
        complaint = ""

    restored, older = testing.restore(e, task)
    e.undone |= older
    problem = deps.install(e.cfg, e.run, e.repo, e.sandbox)
    if problem:
        return failed(e, task, problem, restored), complaint
    changed = e.repo.stage()
    verdict = e.gate.check(task, label)
    e.repo.tidy()
    if not verdict.passed:
        report = describe_failure(e, verdict.report())
        return failed(e, task, report, restored), complaint

    summary = str((answer.data or {}).get("summary") or f"({answer.problem}; checks passed)")
    task.commit = e.repo.commit(f"{task.id}: {task.title}\n\n{summary}")
    task.status = DONE
    outside = [f for f in changed if f not in task.files and f not in task.acceptance]
    task.note = f"Also changed: {', '.join(outside)}" if outside else ""
    e.run.add_progress(f"{task.id} {task.title}: {' '.join(summary.split())}")
    e.run.save()
    e.run.event("done", id=task.id, attempts=task.attempts, commit=task.commit[:8])
    return "", ""


def failed(e: Engine, task: Task, report: str, restored: list[str]) -> str:
    e.run.event("attempt_failed", id=task.id, attempt=task.attempts)
    if restored:
        report = f"Your edits to {', '.join(restored)} were undone.\n\n{report}"
    return report


def give_up(e: Engine, task: Task, reason: str) -> None:
    e.repo.discard()
    if task.tests_ready:
        # Left in place, these failing tests would fail every task that comes after.
        e.repo.remove(task.acceptance)
        if task.borrowed:
            e.repo.put_back(task.borrowed, task.borrowed_from)
        e.repo.commit(f"{task.id}: set its tests aside, the task needs a person")
        task.tests_ready = task.tests_corrected = False
        task.borrowed = []
    task.status = NEEDS_HUMAN
    task.note = reason[:4000]
    e.run.save()
    e.run.event("needs_human", id=task.id)
    alerts.stuck(e, task)
