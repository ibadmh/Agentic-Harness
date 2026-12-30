"""Planning: a design becomes tasks, and code refuses a plan that could not run."""

from __future__ import annotations

import fnmatch
import json
import re
from collections import Counter
from collections.abc import Collection
from graphlib import CycleError, TopologicalSorter
from pathlib import PurePosixPath
from typing import TYPE_CHECKING, Any

from .cases import HOWS, KINDS, check_cases, fill_in, key
from .context import packet, rules, template
from .sessions import STR, STRS, Paused, ask, object_schema
from .state import Case, Run, Task

if TYPE_CHECKING:
    from .engine import Engine

TASK_FIELDS: dict[str, Any] = dict(
    id=STR, title=STR, description=STR, depends_on=STRS, files=STRS, interface=STR,
    acceptance=STRS, criteria=STRS, must_not=STRS,
)  # fmt: skip

CASE_RULES = """\
- `cases` spreads the design's test cases over the tasks. List them by id, each in at least one \
task. Every task needs a normal case and an edge or error case: where the design has none that \
fits, add your own in full, with a new id such as TC-A1.
"""


SMALL = {
    "session": "- Each task is built by a separate session that knows nothing except the project "
    "rules, your goal, its own task entry and short notes on finished tasks. Put everything it "
    "needs in the entry.",
    "size": "- Make each task small enough for one focused session: one behaviour, usually 1 to 5 "
    "files.",
}
LARGE = {
    "session": "- Each task is built by a separate session that reads the design, the project "
    "rules, your goal, its own task entry and short notes on finished tasks. Name the sections of "
    "the design that a task covers instead of repeating them, and keep the entry to what the "
    "design leaves open: decisions, exact names, and where the task ends.",
    "size": "- Give each task as much as one session can build well: a whole area of the design "
    "with its tests, up to about {lines} lines of both together. Splitting further costs time, "
    "because every session has to learn the project again. If the whole design fits, make one "
    "task.\n"
    "- Split where areas meet in a small interface, so that they can be built side by side. What "
    "several of them need goes in one first task, kept as small as it can be.",
}
TESTS_GIVEN = """\
- Before a task is built, another session writes its acceptance tests from your `criteria` and \
`interface`. Those tests, plus every existing check, decide whether the task passes.\
"""
TESTS_OWN = """\
- The session that builds a task also writes its acceptance tests, from your `criteria` and \
`interface`. Those tests, plus every existing check, decide whether the task passes.\
"""


def plan_schema(with_cases: bool, browser: bool) -> dict[str, Any]:
    """A run from before test cases existed has none, and then the planner is not asked."""
    fields = dict(TASK_FIELDS)
    if with_cases:
        kind = {"type": "string", "enum": list(KINDS)}
        how = {"type": "string", "enum": [h for h in HOWS if browser or h != "browser"]}
        new = object_schema(id=STR, feature=STR, steps=STR, expected=STR, kind=kind, how=how)
        fields["cases"] = {"type": "array", "items": {"anyOf": [STR, new]}}
    tasks = {"type": "array", "items": object_schema(**fields)}
    return object_schema(goal=STR, differences=STRS, tasks=tasks)


class PlanError(ValueError):
    pass


def safe_relative(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(p.parts) and not p.is_absolute() and ".." not in p.parts and ".git" not in p.parts


def tidy(paths: list[str]) -> list[str]:
    """./a.py becomes a.py, as git writes it: with the other spelling a task can never pass."""
    return list(dict.fromkeys(str(PurePosixPath(p.strip())) for p in paths))


def no_app(cases: list[Case]) -> str:
    """For the person: only they can say how the app starts."""
    ids = ", ".join(dict.fromkeys(c.id for c in cases if c.how == "browser"))
    return ids and (
        f"{ids}: there is no app to open in a browser. Fill in `[app]` in harness.toml, or make "
        "it a unit or api case"
    )


def check_plan(
    tasks: list[Task],
    acceptance_patterns: list[str],
    existing: Collection[str] = (),
    cases: list[Case] | None = None,
    app_url: str | None = None,
) -> None:
    """Reject a plan the harness could not run. The message, with every problem, goes back to the
    planner. Paths are tidied on the way.

    `existing` are the repo's files, `cases` those of the design. `app_url` None skips that check.
    """
    if not tasks:
        raise PlanError("the plan has no tasks")
    problems = []
    ids = [t.id for t in tasks]
    twice = [i for i, times in Counter(ids).items() if times > 1]
    if twice:
        problems.append(f"task ids are not unique: {', '.join(twice)}")
    for t in tasks:
        t.files, t.acceptance = tidy(t.files), tidy(t.acceptance)
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", t.id):
            problems.append(f"task id {t.id!r} may only use letters, digits, _ and -")
        unknown = set(t.depends_on) - set(ids)
        if unknown:
            problems.append(f"{t.id} depends on unknown tasks: {sorted(unknown)}")
        users = [o.id for o in tasks if t.id in o.depends_on]
        if users and not t.interface.strip():
            problems.append(f"{t.id} has an empty interface, but is needed by {', '.join(users)}")
        if not any(c.strip() for c in t.criteria):
            problems.append(f"{t.id} has no criteria")
        if not t.acceptance:
            problems.append(f"{t.id} has no acceptance test file")
        for path in dict.fromkeys([*t.files, *t.acceptance]):
            if not safe_relative(path):
                problems.append(f"{t.id}: {path!r} is not a path inside the repo")
        for path in t.acceptance:
            if not any(fnmatch.fnmatch(path, p) for p in acceptance_patterns):
                problems.append(
                    f"{t.id}: no test command matches {path!r}; allowed: {acceptance_patterns}"
                )
            if path in t.files:
                problems.append(f"{t.id}: {path!r} is both a source file and an acceptance test")
            if path in existing:
                problems.append(f"{t.id}: {path!r} already exists; name a new acceptance test file")
    owners: dict[str, str] = {}
    for t in tasks:
        for path in t.acceptance:
            if path in owners:
                problems.append(f"{path!r} is the acceptance test of {owners[path]} and {t.id}")
            owners[path] = t.id
    try:
        TopologicalSorter({t.id: t.depends_on for t in tasks}).prepare()
    except CycleError as e:
        problems.append(f"tasks depend on each other in a circle: {e.args[1]}")
    if cases:
        problems += check_cases(tasks, cases).splitlines()
    if app_url == "":
        problems += [no_app([c for t in tasks for c in t.cases])]
    problems = [p for p in problems if p]
    if problems:
        raise PlanError("\n".join(problems))


def crowded(tasks: list[Task]) -> str:
    """Files that keep most tasks apart, since two tasks with the same file never run together."""
    if len(tasks) < 3 or widest(tasks) == 1:
        return ""
    counts = Counter(path for t in tasks for path in set(t.files))
    return "\n".join(
        f"{path!r} is in `files` of {n} of the {len(tasks)} tasks, so these cannot be built "
        "side by side. Leave a page they all report in to one last task, and name it in "
        "`must_not` of the others. Let an early task divide a source file they all extend, so "
        "that each has its own"
        for path, n in counts.items()
        if n > 2 and n > len(tasks) / 2
    )


def read_tasks(data: dict[str, Any], cases: list[Case]) -> list[Task]:
    named = fill_in([t.get("cases", []) for t in data["tasks"]], cases)
    return [Task(**{**t, "cases": c}) for t, c in zip(data["tasks"], named, strict=True)]


def plan(e: Engine, tries: int = 3) -> list[str]:
    """Turn the design into tasks. Returns where the repo and the design disagree."""
    cases, app = e.run.state.cases, e.cfg.app_url
    if not app and (problem := no_app(cases)):
        raise Paused(problem)  # before anything is paid for, since no plan could change it
    patterns = [a.pattern for a in e.cfg.acceptance]
    lines = e.cfg.task_lines
    size = {k: v.replace("{lines}", f"{lines:,}") for k, v in (LARGE if lines else SMALL).items()}
    own = e.cfg.roles["tester"].provider == "none"
    instructions = template(
        "plan", patterns=", ".join(patterns), memory=e.cfg.memory,
        cases=CASE_RULES if cases else "", tests=TESTS_OWN if own else TESTS_GIVEN, **size,
    )  # fmt: skip
    schema = plan_schema(bool(cases), bool(app))
    existing = set(e.repo.files())
    problem = refused = ""
    told = e.cfg.workers == 1
    for n in range(tries):
        prompt = packet(
            instructions,
            [
                ("project_rules", rules(e.repo)),
                ("design", e.run.design),
                ("previous_plan", refused),
                ("previous_plan_rejected", problem),
            ],
        )
        answer = ask(e, "planner", prompt, schema, f"plan-{n + 1}")
        if answer.data is None:
            problem, refused = answer.problem, ""
            continue
        tasks = read_tasks(answer.data, cases)
        try:
            check_plan(tasks, patterns, existing, cases, app)
            if not told and (slow := crowded(tasks)):
                told = True  # it only costs time, so it is not worth a run without a plan
                raise PlanError(slow)
        except PlanError as err:
            # The next session starts empty, so it needs the plan that these problems are about.
            problem, refused = str(err), json.dumps(answer.data)
            e.run.event("plan_rejected", reason=problem)
            continue
        e.run.state.goal = answer.data["goal"]
        e.run.state.tasks = tasks
        e.run.state.status = "planned"
        e.run.save()
        e.run.event("planned", tasks=len(tasks))
        return list(answer.data["differences"])
    raise Paused(f"no usable plan after {tries} tries: {problem}")


def widest(tasks: list[Task]) -> int:
    """How many tasks can run at the same time at most: the widest level of the graph."""
    ids = {t.id for t in tasks}
    graph = TopologicalSorter({t.id: ids & set(t.depends_on) for t in tasks})
    graph.prepare()
    most = 0
    while graph.is_active():
        level = graph.get_ready()
        most = max(most, len(level))
        graph.done(*level)
    return most


def summary(tasks: list[Task]) -> list[str]:
    lines = [f"- Tasks: {len(tasks)}, of which at most {widest(tasks)} can run at the same time"]
    cases = {key(c.id): c for t in tasks for c in t.cases}
    if not cases:
        return lines
    counts = Counter([c.kind for c in cases.values()] + [c.how for c in cases.values()])
    kinds, hows = (", ".join(f"{counts[v]} {v}" for v in values) for values in (KINDS, HOWS))
    lines.append(f"- Test cases: {len(cases)}, by kind {kinds}; by how {hows}")
    added = [c.id for c in cases.values() if c.source == "planner"]
    if added:
        lines.append(f"- Added by planner: {', '.join(added)}")
    for ident, case in cases.items():
        owners = [t.id for t in tasks if any(key(c.id) == ident for c in t.cases)]
        if len(owners) > 1:
            lines.append(f"- {case.id} is shared by {', '.join(owners)}")
    return lines


def case_table(cases: list[Case]) -> list[str]:
    lines = ["| ID | Feature | Steps or input | Expected | Kind | How | From |", "|---" * 7 + "|"]
    for c in cases:
        origin = "added by planner" if c.source == "planner" else "design"
        cells = [c.id, c.feature, c.steps, c.expected, c.kind, c.how, origin]
        plain = [" ".join(x.split()).replace("|", "\\|") for x in cells]
        lines.append(f"| {' | '.join(plain)} |")
    return [*lines, ""]


def plan_text(run: Run, differences: list[str]) -> str:
    """Everything a person approves, since nobody asks them again before the work is done."""
    lines = [f"# Plan for {run.state.id}", "", run.state.goal, "", *summary(run.state.tasks), ""]
    if differences:
        lines += ["## Where the repo and the design differ", ""]
        lines += [f"- {d}" for d in differences] + [""]
    lines += ["## Tasks, in order", ""]
    for t in run.state.tasks:
        after = f" (after {', '.join(t.depends_on)})" if t.depends_on else ""
        lines += [f"### {t.id}: {t.title}{after}", "", t.description, ""]
        lines += [f"- {c}" for c in t.criteria] + [""]
        for name, paths in (("Files", t.files), ("Acceptance tests", t.acceptance)):
            if paths:
                lines += [f"{name}: {', '.join(f'`{p}`' for p in paths)}", ""]
        if t.interface.strip():  # as code, or Markdown would swallow parts such as <T> and *args
            fence = "```"
            while fence in t.interface:
                fence += "`"
            lines += ["Interface:", "", fence, t.interface.strip(), fence, ""]
        if t.must_not:
            lines += ["Must not:", "", *(f"- {m}" for m in t.must_not), ""]
        if t.cases:
            lines += ["Test cases:", "", *case_table(t.cases)]
    return "\n".join(lines)
