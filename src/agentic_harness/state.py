"""Everything a run knows, kept on disk so that a crash or restart loses at most one attempt.

A run is a folder:

    run.json        goal, status, spend, and the tasks with their status
    config.toml     the project's settings, frozen when the run was planned
    design.md       what the person asked for
    progress.md     one entry per finished task, read by later sessions
    events.jsonl    a log of everything that happened
    git/  work/     the repo: history and files are kept apart (see repo.py)
    deps/           installed packages, kept between containers
    packets/ logs/  exactly what each session was shown and what each check printed
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import tempfile
import time
from dataclasses import asdict, dataclass, field
from graphlib import CycleError, TopologicalSorter
from pathlib import Path, PurePosixPath
from typing import Any

QUEUED, RUNNING, DONE, NEEDS_HUMAN = "queued", "running", "done", "needs_human"


class PlanError(ValueError):
    pass


@dataclass
class Task:
    id: str
    title: str
    description: str
    depends_on: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    interface: str = ""
    acceptance: list[str] = field(default_factory=list)
    criteria: list[str] = field(default_factory=list)
    must_not: list[str] = field(default_factory=list)
    # Only the harness writes the fields below.
    status: str = QUEUED
    attempts: int = 0
    tests_ready: bool = False
    tests_corrected: bool = False
    borrowed: list[str] = field(default_factory=list)  # older tests changed for this task
    borrowed_from: str = ""  # the commit that still has them unchanged
    commit: str = ""
    note: str = ""

    def contract(self) -> dict[str, Any]:
        """The part a model needs to see."""
        names = ("id", "title", "description", "depends_on", "files", "interface", "acceptance",
                 "criteria", "must_not")  # fmt: skip
        return {k: v for k, v in asdict(self).items() if k in names}


@dataclass
class RunState:
    id: str
    source: str
    base: str
    branch: str
    goal: str = ""
    # planning -> planned -> approved -> finished; paused needs a person to resume it
    status: str = "planning"
    note: str = ""
    spend_usd: float = 0.0
    review_round: int = 0
    reviewed: bool = False
    open_findings: list[str] = field(default_factory=list)  # blocking, and out of review rounds
    baseline_failing: list[str] | None = None
    setup_hash: str = ""
    tasks: list[Task] = field(default_factory=list)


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


def write_atomic(path: Path, text: str) -> None:
    """Write beside the target, then swap. A power cut leaves the old file or the new one."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class Run:
    def __init__(self, folder: Path, state: RunState):
        self.dir = folder
        self.state = state

    @classmethod
    def create(cls, folder: Path, state: RunState, design: str, config: str) -> Run:
        folder.mkdir(parents=True)
        for sub in ("packets", "logs", "deps"):
            (folder / sub).mkdir()
        (folder / "design.md").write_text(design, encoding="utf-8")
        (folder / "config.toml").write_text(config, encoding="utf-8")
        (folder / "progress.md").write_text("", encoding="utf-8")
        run = cls(folder, state)
        run.save()
        return run

    @classmethod
    def load(cls, folder: Path) -> Run:
        data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        data["tasks"] = [Task(**t) for t in data["tasks"]]
        return cls(folder, RunState(**data))

    def save(self) -> None:
        write_atomic(self.dir / "run.json", json.dumps(asdict(self.state), indent=2) + "\n")

    def event(self, kind: str, **data: Any) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": kind, **data}
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        detail = " ".join(f"{k}={v}" for k, v in data.items())
        print(f"[{line['at'][11:19]}] {kind} {detail}", flush=True)

    @property
    def design(self) -> str:
        return (self.dir / "design.md").read_text(encoding="utf-8")

    def add_progress(self, text: str) -> None:
        with (self.dir / "progress.md").open("a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n\n")

    def recent_progress(self, entries: int = 5) -> str:
        text = (self.dir / "progress.md").read_text(encoding="utf-8")
        return "\n\n".join([e for e in text.split("\n\n") if e.strip()][-entries:])

    def requeue_interrupted(self) -> list[str]:
        """A task still marked running was cut off by a crash or restart."""
        cut = [t for t in self.state.tasks if t.status == RUNNING]
        for t in cut:
            t.status = QUEUED
        if cut:
            self.save()
        return [t.id for t in cut]

    def next_task(self) -> Task | None:
        """The first queued task, in plan order, whose dependencies are all done."""
        done = {t.id for t in self.state.tasks if t.status == DONE}
        for t in self.state.tasks:
            if t.status == QUEUED and set(t.depends_on) <= done:
                return t
        return None
