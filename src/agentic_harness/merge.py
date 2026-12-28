"""The merge queue: a child's work joins the main line one task at a time, checked again.

The merge is worked out in git's history first, so a conflict never touches a file. Then the merged
files are laid in the parent's work folder for the gate, and the branch moves in one step at the
end. Killed at any point, the last commit is still whole and `clean_up` finds the rest.
"""

from __future__ import annotations

import fnmatch
import inspect
import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from . import deps
from .config import Check, ConfigError, parse
from .repo import GitError, Repo
from .sessions import Paused, describe_failure
from .state import DONE, Run, Task

if TYPE_CHECKING:
    from .engine import Engine

HUNK_CHARS = 6000
INTRO = (
    "Your work on this task passed all checks by itself, and so did the main line. {what} "
    "Nothing of your work is on the main line yet.\n"
    "Do the task on the main line as it is now: keep what the finished tasks do there, and add "
    "what this task needs."
)


@dataclass
class Merged:
    ok: bool
    commit: str = ""
    problem: str = ""  # for the child: the conflict, or what the gate said about the merged code


def merge(e: Engine, task: Task, child: Path) -> Merged:
    """Merge a child's branch into the parent's, and keep it only if the gate passes."""
    start = time.monotonic()
    e.standby.wait(e.run.event)
    theirs, copy = Run.load(child), Repo(child)
    built = find_task(theirs, task.id)
    if built is None or built.status != DONE:
        return Merged(False, problem="The task was not finished, so there is nothing to merge.")
    repo = e.repo
    repo.discard()
    theirs_head = repo.fetch(copy)
    mark = f"Harness-Merge: {task.id} {theirs_head}"
    if done := repo.find(e.run.state.base, mark):
        record(e, task, theirs, built, done, start)
        return Merged(True, done)

    # Finished tasks' tests stay as the main line has them, whatever the child did to them.
    may_change = {*task.acceptance, *task.files, *built.borrowed}
    finished = {p for t in e.run.state.tasks if t.status == DONE for p in t.acceptance}
    protected = (finished - may_change) & set(repo.files())
    tree, conflicts, notes = repo.merged_tree(theirs_head)
    if conflicts := [f for f in conflicts if f not in protected]:
        e.run.event("merge_failed", id=task.id, why="conflict", files=", ".join(conflicts)[:400])
        return Merged(False, problem=describe_conflict(e, theirs_head, tree, conflicts, notes))

    repo.lay(tree)
    changed = repo.staged()
    new_manifest = bool(set(changed) & set(e.cfg.setup_inputs))
    if new_manifest:
        # Until this install is complete the packages match no manifest, and a restart must know.
        e.run.state.setup_hash = ""
        e.run.save()
    problem = deps.install(e.cfg, e.run, repo, e.sandbox)
    if new_manifest and not problem:
        repo.stage()  # an install can bring a lock file up to date, as it does for a builder
    restored = sorted(protected & set(repo.staged()))
    if restored:
        repo.put_back(restored, "HEAD")
    tree, changed = repo.staged_tree(), repo.staged()

    how = "skipped"
    if problem or not already_checked(e, theirs, built, copy, tree, changed):
        how = "run"
        if not problem:
            label = f"{task.id}-merge-{task.merge_tries + 1}"
            # Checks that depend on what changed came with 0.2.
            known = inspect.signature(e.gate.check).parameters
            extra: dict[str, Any] = {"changed": changed} if "changed" in known else {}
            verdict = e.gate.check(task, label, **extra)
            problem = "" if verdict.passed else describe_failure(e, verdict.report())
    if problem:
        put_parent_back(e)
        e.run.event("merge_failed", id=task.id, why="gate")
        return Merged(False, problem=describe_red(problem, restored, copy.ignored()))

    title = " ".join(f"{task.id}: {task.title}".split())
    trailers = f"{mark}\nHarness-Gate: {how}"
    if restored:
        trailers += f"\nHarness-Restored: {', '.join(restored)}"
    commit = repo.commit_merge(tree, theirs_head, f"{title}\n\n{trailers}")
    record(e, task, theirs, built, commit, start)
    return Merged(True, commit)


def clean_up(e: Engine) -> None:
    """After a restart: undo a half-finished merge, and record one that was committed.

    Call it before anything else uses the work folder. The packages are put right by the install
    that every start of a run does.
    """
    e.repo.unlock()
    e.repo.discard()
    for task in e.run.state.tasks:
        child = e.run.dir / "children" / task.id
        if task.status == DONE or not (child / "run.json").is_file():
            continue
        try:
            theirs, theirs_head = Run.load(child), Repo(child).head()
        except (OSError, ValueError, TypeError, GitError):
            continue  # the child was cut off while it was being made, so it was never merged
        built = find_task(theirs, task.id)
        done = e.repo.find(e.run.state.base, f"Harness-Merge: {task.id} {theirs_head}")
        if built and done:
            record(e, task, theirs, built, done, time.monotonic())


def find_task(run: Run, ident: str) -> Task | None:
    return next((t for t in run.state.tasks if t.id == ident), None)


def already_checked(
    e: Engine, theirs: Run, built: Task, copy: Repo, tree: str, changed: list[str]
) -> bool:
    """True when the child's gate passed on exactly these files, with every check there is."""
    if tree != copy.tree() or theirs.state.status != "finished" or built.commit != copy.head():
        return False
    if copy.ignored():
        return False  # its gate could read files that are not in its commit
    try:
        cfg = parse((theirs.dir / "config.toml").read_text(encoding="utf-8"))
    except (OSError, ConfigError):
        return False
    ours = (e.cfg.checks, e.cfg.acceptance, e.cfg.setup, e.cfg.setup_inputs)
    if (cfg.checks, cfg.acceptance, cfg.setup, cfg.setup_inputs) != ours:
        return False
    if set(theirs.state.baseline_failing or []) - set(e.run.state.baseline_failing or []):
        return False
    # The child's gate saw what its last commit changed, without the tests committed before it.
    seen = copy.changed_between(f"{built.commit}^", built.commit)
    return not any(covers(c, changed) and not covers(c, seen) for c in e.cfg.checks)


def covers(check: Check, files: list[str]) -> bool:
    return any(fnmatch.fnmatch(f, p) for f in files for p in check.paths)


def put_parent_back(e: Engine) -> None:
    e.repo.discard()
    # The packages may be those of the merged manifest. If the old ones cannot be installed
    # either, the network is the likely cause and not the child's work.
    problem = deps.install(e.cfg, e.run, e.repo, e.sandbox)
    if problem:
        raise Paused(problem)


def record(e: Engine, task: Task, theirs: Run, built: Task, commit: str, start: float) -> None:
    """Copy the child's result into the parent's task. Done again after a crash, it adds nothing.

    What the merge did is read from its commit, so that a restart records the same.
    """
    if task.status == DONE:
        return
    task.status, task.commit = DONE, commit
    task.attempts, task.history = built.attempts, built.history
    task.tests_ready, task.cases = built.tests_ready, built.cases
    restored = e.repo.trailer(commit, "Harness-Restored")
    undone = f"Its edits to tests of finished tasks were undone: {restored}" if restored else ""
    task.note = "\n".join(n for n in (built.note, undone) if n)

    entries = (theirs.dir / "progress.md").read_text(encoding="utf-8").split("\n\n")
    name = f"{task.id} {task.title}"
    entry = next((x.strip() for x in reversed(entries) if x.strip().startswith(name)), name)
    if entry not in (e.run.dir / "progress.md").read_text(encoding="utf-8").split("\n\n"):
        e.run.add_progress(entry)
    e.run.save()
    e.run.event("merged", id=task.id, commit=commit[:8],
                seconds=round(time.monotonic() - start, 1),
                gate=e.repo.trailer(commit, "Harness-Gate"))  # fmt: skip


def describe_red(problem: str, restored: list[str], hidden: list[str]) -> str:
    what = "Put together they merge without a conflict, but fail."
    parts = [INTRO.format(what=what)]
    if restored:
        parts.append(f"Your edits to {', '.join(restored)} were undone: finished tasks own them.")
    if hidden:
        names = ", ".join(hidden[:10])
        parts.append(f"Git ignores these files of yours, so they were not merged: {names}")
    return "\n\n".join([*parts, problem])


def describe_conflict(
    e: Engine, theirs_head: str, tree: str, files: list[str], notes: list[str]
) -> str:
    """What a session needs to do the work again beside what is there now."""
    since = e.repo.fork_point(theirs_head)
    done = [t for t in e.run.state.tasks if t.status == DONE]
    lines, hunks = [], []
    for path in files:
        titles = e.repo.titles(since, path)
        by = [f"{t.id} ({t.title})" for t in done if any(x.startswith(f"{t.id}: ") for x in titles)]
        lines.append(
            f"- {path}" + (f", changed since you started by {', '.join(by)}" if by else "")
        )
        if found := conflict_hunks(e.repo.read(tree, path)):
            hunks.append(f"{path}:\n{found}")
    what = "But both changed the same places, so they could not be put together."
    said = "\n".join(f"- {n}" for n in notes)
    said = said.replace(theirs_head, "your work").replace("HEAD", "the main line")
    text = "\n\n".join(hunks)
    if len(text) > HUNK_CHARS:
        text = f"{text[:HUNK_CHARS]}\n[... {len(text) - HUNK_CHARS} characters cut ...]"
    parts = [INTRO.format(what=what), "Files in conflict:\n" + "\n".join(lines[:50])]
    parts += [f"What git says:\n{said[:3000]}"] if said else []
    parts += [f"The places in conflict:\n{text}"] if text else []
    return "\n\n".join(parts)


def conflict_hunks(text: str) -> str:
    """The parts between conflict marks, with two lines around each."""
    lines = text.splitlines()
    keep: set[int] = set()
    start = None
    for i, line in enumerate(lines):
        if line.startswith("<<<<<<< "):
            start = i
        elif line.startswith(">>>>>>> ") and start is not None:
            lines[start], lines[i] = "<<<<<<< the main line", ">>>>>>> your work"
            keep |= set(range(max(0, start - 2), min(len(lines), i + 3)))
            start = None
    out: list[str] = []
    for i in sorted(keep):
        if out and i - 1 not in keep:
            out.append("...")
        out.append(lines[i])
    return "\n".join(out)
