"""Everything a run knows, kept on disk so that a crash or restart loses at most one attempt.

A run is a folder:

    run.json        goal, status, spend, and the tasks with their status
    config.toml     the project's settings, frozen when the run was planned
    design.md       what the person asked for
    progress.md     one entry per finished task, read by later sessions
    events.jsonl    a log of everything that happened
    git/  work/     the repo: history and files are kept apart (see repo.py)
    packages/       installed packages, one folder per set of manifests (see deps.py)
    shared/         files the harness gives every session to read, such as the diff
    children/       one folder like this one per task that is built beside others
    packets/ logs/  exactly what each session was shown and what each check printed
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

QUEUED, RUNNING, DONE, NEEDS_HUMAN = "queued", "running", "done", "needs_human"


@dataclass
class Case:
    """One thing that must be true, agreed before anything is built."""

    id: str
    feature: str = ""
    steps: str = ""
    expected: str = ""
    kind: str = "normal"  # normal, edge or error
    how: str = "unit"  # unit, api or browser
    source: str = "design"  # design, or planner when the planner added it


@dataclass
class Finding:
    """A blocking problem from a review. It stays open until something settles it."""

    id: str
    title: str
    file: str = ""
    problem: str = ""
    how_to_test: str = ""
    round: int = 0
    status: str = "open"  # open, fixed or dismissed
    task: str = ""  # the task that has to fix it
    commit: str = ""
    note: str = ""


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
    cases: list[Case] = field(default_factory=list)
    # Only the harness writes the fields below.
    status: str = QUEUED
    attempts: int = 0
    tests_ready: bool = False
    tests_corrected: bool = False
    borrowed: list[str] = field(default_factory=list)  # older tests changed for this task
    borrowed_from: str = ""  # the commit that still has them unchanged
    commit: str = ""
    note: str = ""
    # One entry per failed attempt: attempt, role, label, checks (names), timed_out, disputed,
    # cost_usd and report (shortened). A restart and the alert both read it.
    history: list[dict[str, Any]] = field(default_factory=list)
    blocked: str = ""  # why the builder says this task cannot be done as written
    alerted: bool = False
    merge_tries: int = 0
    solo: bool = False  # run it with no other task beside it, after a failed merge

    def contract(self) -> dict[str, Any]:
        """The part a model needs to see."""
        names = ("id", "title", "description", "depends_on", "files", "interface", "acceptance",
                 "criteria", "must_not", "cases")  # fmt: skip
        return {k: v for k, v in asdict(self).items() if k in names and (v or k != "cases")}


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
    parent: str = ""  # the parent run's id, when this run is a child that builds one task
    budget_usd: float = 0.0  # replaces the setting when a person or the parent sets it
    children_usd: dict[str, float] = field(default_factory=dict)  # part of spend_usd, by task
    plan_used: dict[str, float] = field(default_factory=dict)  # share of each usage window, 0 to 1
    reviewed_commit: str = ""  # the last commit a review has seen
    findings: list[Finding] = field(default_factory=list)
    cases: list[Case] = field(default_factory=list)  # the test cases in the design
    tasks: list[Task] = field(default_factory=list)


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
        for sub in ("packets", "logs", "deps", "shared"):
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
        data["tasks"] = [
            Task(**{**t, "cases": [Case(**c) for c in t.get("cases", [])]}) for t in data["tasks"]
        ]
        data["findings"] = [Finding(**f) for f in data.get("findings", [])]
        data["cases"] = [Case(**c) for c in data.get("cases", [])]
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
