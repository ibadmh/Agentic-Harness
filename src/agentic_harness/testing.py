"""Acceptance tests: written before the code, seen to fail, committed alone, then protected."""

from __future__ import annotations

import fnmatch
import os
import re
from itertools import count
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from . import cases, deps
from .claude import Answer
from .context import task_packet
from .gate import passes
from .sandbox import read_untrusted
from .sessions import STR, ask, object_schema
from .state import Task

if TYPE_CHECKING:
    from .engine import Engine

TESTS_SCHEMA = object_schema(summary=STR)
REPAIR = (
    "Your files are still in place. Every test command has to fail until the feature is built, "
    "and a run in which every test is skipped counts as passed. If the feature really exists "
    "already, leave the tests as they are and say so."
)


def write_tests(e: Engine, task: Task, objection: str = "") -> str:
    """Have the tests written and commit them alone, before any code. Returns a problem.

    Each kind of fault is sent back once: unusable files, missing case ids, and tests that did not
    fail. Tests that still do not fail are kept, because the feature may exist already, and that
    is recorded for the reviewer and the person. A correction (`objection`) that leaves no usable
    files is not sent back, since the tests it was meant to correct are still there.
    """
    # Without a tester only corrections come here, from builders that object to an older test.
    who = "tester" if e.cfg.roles["tester"].provider != "none" else "escalation"
    told = {"files"} if objection else set()
    event = "tests_never_failed"
    problem, doubt, first = objection, "", None
    for n in count(1):
        name = f"{task.id}-tests-{n}"
        if objection:
            name = f"{task.id}-tests-fix" + (f"-{n}" if n > 1 else "")
        answer = ask(e, who, tester_prompt(e, task, problem), TESTS_SCHEMA, name)
        kind, fault = check_files(e, task, answer)
        if fault and first:
            e.repo.discard()
            e.repo.bring_back(first, keep=[])
            kind, fault = "proof", doubt  # unproven tests are better than none
        elif not fault:
            broken = deps.install(e.cfg, e.run, e.repo, e.sandbox)
            if broken:  # not the tester's fault; the build reports it in full
                told.add("proof")
                event = "tests_not_run"
                fault = f"The tests could not be run before the build: {broken.splitlines()[0]}"
            else:
                fault = never_failed(e, task, name)
            e.repo.tidy()
            kind, doubt = "proof", fault

        if not fault or (kind == "proof" and kind in told):
            e.repo.commit(f"{task.id}: acceptance tests\n\n{task.title}")
            task.tests_ready, task.note = True, fault
            e.run.save()
            if fault:
                e.run.event(event, id=task.id, why=fault)
            return ""
        if kind in told:
            e.repo.discard()
            return fault
        told.add(kind)
        if kind == "files":
            e.repo.discard()
        elif kind == "proof":
            first = e.repo.set_aside()
            e.repo.bring_back(first, keep=[])
            fault = f"{fault}\n{REPAIR}"
        problem = f"{fault}\n\n{objection}".strip()
    raise AssertionError("unreachable")


def tester_prompt(e: Engine, task: Task, problem: str) -> str:
    """The packet. Its line about case ids is only there for a task that has cases."""
    text = task_packet("tests", e.cfg, e.run, e.repo, task, problem)
    return re.sub(r"\{cases\}(.*\n)", r"\1" if task.cases else "", text, count=1)


def check_files(e: Engine, task: Task, answer: Answer) -> tuple[str, str]:
    """Stage the tester's files and nothing else. Returns the kind of fault and the fault."""
    wanted = task.acceptance + task.borrowed
    remove_planted(e)
    extra = [f for f in e.repo.stage() if f not in wanted]
    if extra:
        e.repo.unstage(extra)
    e.repo.tidy()  # what a .gitignore of the tester's own was hiding shows up only now
    if answer.data is None:
        return "files", answer.problem or "the session ended without an answer"
    return unusable(e, task, wanted)


def unusable(e: Engine, task: Task, wanted: list[str]) -> tuple[str, str]:
    """What is wrong with these staged test files. Returns the kind of fault and the fault."""
    # A link could be pointed elsewhere later, and git would never commit an ignored file.
    staged = set(e.repo.files())
    missing = [f for f in wanted if f not in staged or (e.repo.work / f).is_symlink()]
    if missing:
        why = "not created, or are links or ignored by git"
        return "files", f"these files were {why}: {', '.join(missing)}"
    if task.cases:
        texts = {f: read_test(e.repo.work / f) for f in task.acceptance}
        ids = cases.missing_ids(task, texts)
        if ids:
            return "cases", f"no test names these case ids: {', '.join(ids)}"
    return "", ""


def read_test(path: Path) -> str:
    try:
        return read_untrusted(path, 1_000_000)
    except OSError:
        return ""


def never_failed(e: Engine, task: Task, name: str, minutes: float | None = None) -> str:
    """Run the task's own tests while its code is absent. Returns which commands did not fail.

    An exit code is all that every test runner has in common, so the rule is: exit 0 means the
    command proved nothing, whether its tests passed or were all skipped. This cannot see one
    empty or skipped test beside another that fails, and it cannot tell why a command failed: a
    syntax error in the test counts as a failure too.
    """
    ran = e.gate.try_tests(task, name, minutes)
    if not ran:
        return f"No test command runs {', '.join(task.acceptance)}."
    passed = [f"`{command}`" for command, out in ran if passes(out)]
    return f"These tests passed before the code was written: {', '.join(passed)}" if passed else ""


def restore(e: Engine, task: Task) -> tuple[list[str], set[str]]:
    """Put protected tests back. Returns what had been changed, and which of it is older tests.

    A task may change an older test only when its approved `files` name that test, for example
    because the review found the mistake in the test itself.
    """
    older = older_tests(e, task)
    restored = e.repo.restore([*task.acceptance, *sorted(older)])
    return restored + remove_planted(e), set(restored) & older


def older_tests(e: Engine, task: Task) -> set[str]:
    """The committed tests this task may not change: those of other tasks, those the project had
    before the run, and any conftest.py, since that one file can switch off every test."""
    head = committed(e, "HEAD")
    older = {p for t in e.run.state.tasks for p in t.acceptance}
    older |= {p for p in committed(e, e.run.state.base) if is_protected(e, p)}
    older |= {p for p in head if is_conftest(p) and is_protected(e, p)}
    return (older & head) - set(task.acceptance) - set(task.files)


def committed(e: Engine, commit: str) -> set[str]:
    return set(e.repo._git("ls-tree", "-r", "-z", "--name-only", commit).split("\0")) - {""}


def is_protected(e: Engine, path: str) -> bool:
    return any(fnmatch.fnmatch(path, pattern) for pattern in e.cfg.protect)


def is_conftest(path: str) -> bool:
    return PurePosixPath(path).name == "conftest.py"


def remove_planted(e: Engine) -> list[str]:
    """Delete every new conftest.py that no approved file list names. Returns their paths.

    It looks at the folder and not only at git, because a builder can have git ignore the file.
    Folders without any file of the project, such as installed packages, are left alone.
    Stage again afterwards: the index may still hold what was deleted here.
    """
    e.repo.stage()
    folders = {str(parent) for f in e.repo.files() for parent in PurePosixPath(f).parents}
    allowed = committed(e, "HEAD") | {
        p for t in e.run.state.tasks for p in [*t.files, *t.acceptance]
    }
    planted = []
    for root, _, names in os.walk(e.repo.work):  # does not follow links
        folder = PurePosixPath(Path(root).relative_to(e.repo.work).as_posix())
        path = str(folder / "conftest.py")
        if "conftest.py" not in names or str(folder) not in folders or path in allowed:
            continue
        if is_protected(e, path):
            (Path(root) / "conftest.py").unlink()
            planted.append(path)
    return sorted(planted)
