"""Taking a person's own fix as the result of a task that the harness gave up on.

The gate judges it like any other work. If it does not pass, the run stays as it was.
"""

from __future__ import annotations

import copy
from pathlib import Path
from typing import TYPE_CHECKING

from . import cases, deps
from .gate import acceptance_commands
from .repo import GitError, Repo, git
from .sandbox import read_untrusted
from .state import DONE, Task

if TYPE_CHECKING:
    from .engine import Engine


def find_commit(source: Path, name: str) -> str:
    """The full id of a commit or branch in a person's repo."""
    try:
        return git(
            "rev-parse", "--verify", "--end-of-options", f"{name}^{{commit}}", cwd=source
        ).strip()
    except GitError:
        raise GitError(f"{source} has no commit or branch called {name}") from None


def bring(repo: Repo, source: Path, commit: str) -> str:
    """Stage everything the commit has that the run does not. Returns a problem, or nothing."""
    # Version 2 can fetch any commit by its id, so nothing has to be written to the source.
    repo._git("-c", "protocol.version=2", "fetch", "--quiet", "--no-tags", str(source), commit)
    try:
        # --squash neither commits nor records a merge. --ff undoes a merge.ff=only setting.
        repo._git("merge", "--squash", "--ff", "--quiet", commit)
    except GitError:
        clash = repo._git("diff", "--name-only", "--diff-filter=U", "-z").split("\0")
        if any(clash):
            return f"it conflicts with the run's own code in {', '.join(filter(None, clash))}"
        raise
    return ""


def adopt(e: Engine, task: Task, source: Path, commit: str) -> str:
    """Check the commit and make it this task's result. Returns why not, or nothing."""
    state = e.run.state
    before = copy.deepcopy(state)
    e.repo.discard()  # what a cut-off session left behind would be thrown away on resuming too
    try:
        return check_and_commit(e, task, source, commit)
    finally:
        if task.status != DONE:
            if state.setup_hash != before.setup_hash:
                before.setup_hash = ""  # other packages are installed now, so install again
            e.run.state = before
            e.run.save()
            e.repo.discard()


def check_and_commit(e: Engine, task: Task, source: Path, commit: str) -> str:
    problem = bring(e.repo, source, commit)
    if problem:
        return problem
    changed = e.repo.stage()
    if not changed:
        return "it has no changes that the run does not have already"
    # Giving up removed the task's own tests, so only the person's commit can have them.
    missing = [f for f in task.acceptance if f not in e.repo.files()]
    task.acceptance = [f for f in task.acceptance if f not in missing]
    skipped = set(e.run.state.baseline_failing or [])
    if not acceptance_commands(e.cfg, task) and {c.name for c in e.cfg.checks} <= skipped:
        return f"nothing here can check it. Add tests to the commit, as {', '.join(missing)}"

    problem = deps.install(e.cfg, e.run, e.repo, e.sandbox)
    if problem:
        # Half an installation may be left, and the old packages must come back.
        e.run.state.setup_hash = "failed"
        return problem
    verdict = e.gate.check(task, f"{task.id}-adopt")
    e.repo.tidy()
    if not verdict.passed:
        return f"the checks failed:\n\n{verdict.report()}"

    notes = [f"Adopted from {commit[:8]}."]
    if missing:
        notes.append(f"It has no tests of its own at {', '.join(missing)}.")
    if task.cases:
        tests = {f: read_untrusted(e.repo.work / f, 1_000_000) for f in task.acceptance}
        if untested := cases.missing_ids(task, tests):
            notes.append(f"No test names {', '.join(untested)}.")
    outside = [f for f in changed if f not in task.files and f not in task.acceptance]
    if outside:
        notes.append(f"Also changed: {', '.join(outside)}")
    task.commit = e.repo.commit(f"{task.id}: {task.title}\n\nAdopted from {commit}")
    task.status, task.blocked, task.note = DONE, "", " ".join(notes)
    e.run.state.reviewed = False
    e.run.add_progress(f"{task.id} {task.title}: done by a person.")
    e.run.save()
    e.run.event("adopted", id=task.id, commit=task.commit[:8])
    return ""
