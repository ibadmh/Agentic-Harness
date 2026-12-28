"""Planning: a design becomes tasks, and code refuses a plan that could not run."""

from __future__ import annotations

import fnmatch
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from .context import packet, rules, template
from .sessions import STR, STRS, Paused, ask, object_schema
from .state import Run, Task

if TYPE_CHECKING:
    from .engine import Engine

PLAN_SCHEMA = object_schema(
    goal=STR,
    differences=STRS,
    tasks={
        "type": "array",
        "items": object_schema(
            id=STR, title=STR, description=STR, depends_on=STRS, files=STRS, interface=STR,
            acceptance=STRS, criteria=STRS, must_not=STRS,
        ),
    },
)  # fmt: skip


class PlanError(ValueError):
    pass


def safe_relative(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(path) and not p.is_absolute() and ".." not in p.parts and ".git" not in p.parts


def check_plan(tasks: list[Task], acceptance_patterns: list[str]) -> None:
    """Reject a plan the harness could not run. The message goes back to the planner."""
    if not tasks:
        raise PlanError("the plan has no tasks")
    ids = [t.id for t in tasks]
    if len(set(ids)) != len(ids):
        raise PlanError("task ids are not unique")
    for t in tasks:
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", t.id):
            raise PlanError(f"task id {t.id!r} may only use letters, digits, _ and -")
        unknown = set(t.depends_on) - set(ids)
        if unknown:
            raise PlanError(f"{t.id} depends on unknown tasks: {sorted(unknown)}")
        if not t.acceptance:
            raise PlanError(f"{t.id} has no acceptance test file")
        for path in [*t.files, *t.acceptance]:
            if not safe_relative(path):
                raise PlanError(f"{t.id}: {path!r} is not a path inside the repo")
        for path in t.acceptance:
            if not any(fnmatch.fnmatch(path, p) for p in acceptance_patterns):
                raise PlanError(
                    f"{t.id}: no test command matches {path!r}; allowed: {acceptance_patterns}"
                )
            if path in t.files:
                raise PlanError(f"{t.id}: {path!r} is both a source file and an acceptance test")
    owners: dict[str, str] = {}
    for t in tasks:
        for path in t.acceptance:
            if path in owners:
                raise PlanError(f"{path!r} is the acceptance test of {owners[path]} and {t.id}")
            owners[path] = t.id
    try:
        TopologicalSorter({t.id: t.depends_on for t in tasks}).prepare()
    except CycleError as e:
        raise PlanError(f"tasks depend on each other in a circle: {e.args[1]}") from e


def plan(e: Engine, tries: int = 3) -> list[str]:
    """Turn the design into tasks. Returns where the repo and the design disagree."""
    patterns = [a.pattern for a in e.cfg.acceptance]
    instructions = template("plan", patterns=", ".join(patterns), memory=e.cfg.memory)
    problem = ""
    for n in range(tries):
        prompt = packet(
            instructions,
            [
                ("project_rules", rules(e.repo)),
                ("design", e.run.design),
                ("previous_plan_rejected", problem),
            ],
        )
        answer = ask(e, "planner", prompt, PLAN_SCHEMA, f"plan-{n + 1}")
        if answer.data is None:
            problem = answer.problem
            continue
        tasks = [Task(**t) for t in answer.data["tasks"]]
        try:
            check_plan(tasks, patterns)
        except PlanError as err:
            problem = str(err)
            e.run.event("plan_rejected", reason=problem)
            continue
        e.run.state.goal = answer.data["goal"]
        e.run.state.tasks = tasks
        e.run.state.status = "planned"
        e.run.save()
        e.run.event("planned", tasks=len(tasks))
        return list(answer.data["differences"])
    raise Paused(f"no usable plan after {tries} tries: {problem}")


def plan_text(run: Run, differences: list[str]) -> str:
    lines = [f"# Plan for {run.state.id}", "", run.state.goal, ""]
    if differences:
        lines += ["## Where the repo and the design differ", ""]
        lines += [f"- {d}" for d in differences] + [""]
    lines += ["## Tasks, in order", ""]
    for t in run.state.tasks:
        after = f" (after {', '.join(t.depends_on)})" if t.depends_on else ""
        lines += [f"### {t.id}: {t.title}{after}", "", t.description, ""]
        lines += [f"- {c}" for c in t.criteria] + [""]
    return "\n".join(lines)
