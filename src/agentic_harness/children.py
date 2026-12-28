"""Child runs: the harness calling itself to build one task in a copy of its own.

What a child has done is in its own run.json, so it can be cut off at any moment. Its status says
what to do with it next:

    planning    its copy of the code is not ready, or is out of date: start it afresh
    approved    being built, or cut off: carry on
    paused      it had to stop: carry on once the run is resumed
    finished    built or given up. Once that is settled, its work/ and git/ are gone
"""

from __future__ import annotations

import contextlib
import ctypes
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import TYPE_CHECKING, Any

from . import alerts
from .attempts import give_up
from .context import shorten_log
from .merge import Merged
from .repo import Repo
from .sandbox import tail
from .schedule import free_memory_mb, megabytes, pick
from .sessions import Paused
from .state import DONE, NEEDS_HUMAN, QUEUED, RUNNING, Run, RunState, Task, write_atomic

if TYPE_CHECKING:
    from .engine import Engine

COMMAND = [sys.executable, "-m", "agentic_harness", "child"]
PARENT = "AGENTIC_HARNESS_PARENT"  # the parent's process id, for the child
RESTARTS = 2  # after a crash
WAIT_SECONDS, POLL_SECONDS = 5.0, 0.3
STOP_SECONDS = 30.0  # for a child to remove its containers
SMALLEST_SHARE = 2.0  # dollars; with less, a child would stop again after one session
# What the parent takes over from the child's copy of the task.
RESULTS = ("attempts", "tests_corrected", "borrowed", "borrowed_from", "note", "history",
           "blocked", "alerted")  # fmt: skip


@dataclass
class Finished:
    """A child that has stopped. `status` is that of its run: finished or paused."""

    task_id: str
    folder: Path
    status: str
    note: str = ""


def spawn(folder: Path) -> subprocess.Popen[bytes]:
    """Start a child in its own process group, so that Ctrl+C reaches only the parent."""
    with (folder / "child.log").open("ab") as log:
        return subprocess.Popen(
            [*COMMAND, str(folder)], stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            process_group=0, env={**os.environ, PARENT: str(os.getpid())},
        )  # fmt: skip


class Children:
    """The parent's side. Only the parent writes the parent's run.json."""

    def __init__(self, e: Engine):
        self.e = e
        self.state = e.run.state
        self.procs: dict[str, subprocess.Popen[bytes]] = {}
        self.budgets: dict[str, float] = {}
        self.plan_seen: dict[str, dict[str, float]] = {}
        self.crashes: dict[str, int] = {}
        self.shown: dict[str, int] = {}  # how much of each child.log was printed here
        self.stopped: list[Finished] = []  # not yet returned by wait()

    def folder(self, task_id: str) -> Path:
        return self.e.run.dir / "children" / task_id

    def recover(self) -> None:
        """After a restart: take up the children that were cut off, or start them again."""
        end_processes(self.folder(t.id) for t in self.state.tasks)
        cut = []
        for task in self.state.tasks:
            child = self._load(task.id)
            if child:
                self._count(task.id, child)
            if task.status in {DONE, NEEDS_HUMAN}:
                self.discard(task)
                continue
            task.status = QUEUED
            if child and child.state.status == "finished" and (child.dir / "git").is_dir():
                task.status = RUNNING
                self.stopped.append(Finished(task.id, child.dir, "finished", child.state.note))
            elif child and child.state.status in {"approved", "paused"}:
                cut.append(task)
        self.e.run.save()
        if cut or self.stopped:
            built = ",".join(f.task_id for f in self.stopped)
            again = ",".join(t.id for t in cut)
            self.e.run.event("children_recovered", built=built, cut_off=again)
        self.start_ready([t for t in self.state.tasks if t.status != QUEUED or t in cut])
        for task in self.state.tasks:
            if task.status == NEEDS_HUMAN:
                alert(self.e, task)

    def start_ready(self, tasks: list[Task]) -> None:
        """Start as many of these as there are slots, memory and money for."""
        cfg = self.e.cfg
        free, need = free_memory_mb(), megabytes(cfg.memory)
        for task in pick(tasks, self.running(), cfg.workers, free, need):
            if self.left() <= 0:
                break
            self.start(task)

    def start(self, task: Task, failure: str = "") -> None:
        """Start `agentic-harness child <run>/children/<task id>` from the parent's last commit.

        `failure` is what went wrong when this task's work was merged, if it was. A child that
        was cut off or paused carries on from where it was.
        """
        if failure:
            self.hand_back(task, failure)
        task.status = RUNNING
        self.e.run.save()
        child = self._load(task.id)
        if child is None or child.state.status not in {"approved", "paused"}:
            child = self._prepare(task, child)
        # An equal part of what is left. A child that needs more pauses, and gets another part.
        left = self.left()
        slots = max(1, self.e.cfg.workers - len(self.procs))
        share = min(left, max(left / slots, SMALLEST_SHARE))
        self.budgets[task.id] = child.state.budget_usd = child.state.spend_usd + share
        child.state.plan_used = dict(self.state.plan_used)
        self.plan_seen[task.id] = dict(self.state.plan_used)
        child.state.status, child.state.note = "approved", ""
        child.save()
        self.crashes.pop(task.id, None)
        self._launch(task.id)
        self.e.run.event("child_started", id=task.id, budget=round(share, 2))

    def _prepare(self, task: Task, old: Run | None) -> Run:
        """The child's folder, with a fresh copy of the code. Its logs and spending stay."""
        parent, folder = self.e.run, self.folder(task.id)
        if old is None:  # the folder may still be there, half made
            remove(folder)
            self.state.children_usd.pop(task.id, None)
        fresh = replace(
            task, status=QUEUED, attempts=0, tests_ready=False, tests_corrected=False,
            borrowed=[], borrowed_from="", commit="", note="", blocked="",
        )  # fmt: skip
        state = RunState(
            id=f"{self.state.id}.{task.id}", source=self.state.source, base=self.state.base,
            branch=f"{self.state.branch}-{task.id}", goal=self.state.goal, reviewed=True,
            spend_usd=old.state.spend_usd if old else 0.0, parent=self.state.id,
            baseline_failing=self.state.baseline_failing, setup_hash=self.state.setup_hash,
            cases=self.state.cases, tasks=[t for t in self.state.tasks if t.status == DONE],
        )  # fmt: skip
        state.tasks.append(fresh)
        config = (parent.dir / "config.toml").read_text(encoding="utf-8")
        if old is None:
            child = Run.create(folder, state, parent.design, config)
        else:
            child = Run(folder, state)
            child.save()
            write_atomic(folder / "design.md", parent.design)
            write_atomic(folder / "config.toml", config)
        progress = (parent.dir / "progress.md").read_text(encoding="utf-8")
        write_atomic(folder / "progress.md", progress)
        remove(folder / "work")
        remove(folder / "git")
        write_atomic(folder / "started_from", self.e.repo.head())
        Repo.for_child(parent.dir, folder, state.branch)
        return child

    def _launch(self, task_id: str) -> None:
        log = self.folder(task_id) / "child.log"
        self.shown[task_id] = log.stat().st_size if log.is_file() else 0
        p = self.procs[task_id] = spawn(self.folder(task_id))
        write_atomic(self.folder(task_id) / "child.pid", f"{p.pid} {started(p.pid)}")

    def hand_back(self, task: Task, failure: str) -> None:
        """Queue a task whose work did not merge. Its next child is told what went wrong."""
        self.keep_diff(task)
        report = (
            f"{shorten_log(failure)}\n\nThis happened when your work was merged with that of "
            "others. You now have their code, but not your own earlier work. Its diff is in "
            "/shared/earlier.diff: use what still fits."
        )
        task.history.append({
            "attempt": task.attempts, "role": "merge", "label": f"{task.id}-merge", "checks": [],
            "timed_out": False, "disputed": False, "cost_usd": 0.0, "report": report,
        })  # fmt: skip
        task.status = QUEUED
        self.e.run.save()
        if child := self._load(task.id):
            child.state.status = "planning"
            child.save()

    def keep_diff(self, task: Task) -> None:
        """Save what a child built, before its copy of the code goes."""
        folder = self.folder(task.id)
        if (folder / "git").is_dir():
            diff = Repo(folder).diff((folder / "started_from").read_text())
            write_atomic(folder / "shared" / "earlier.diff", diff)

    def discard(self, task: Task) -> None:
        """Remove the code of a settled child. The dashboard still reads the rest."""
        for name in ("work", "git"):  # git/ last, because it marks a child as not settled
            remove(self.folder(task.id) / name)

    def running(self) -> set[str]:
        """Tasks that are being built, or are built and not settled yet."""
        return {t.id for t in self.state.tasks if t.status == RUNNING}

    def wait(self) -> list[Finished]:
        """Block until a child stops or a few seconds pass. Also brings spending up to date."""
        for task_id in self.procs:
            self.show(task_id)
            if child := self._load(task_id):
                self._count(task_id, child)
        end = time.monotonic() + WAIT_SECONDS
        while self.procs and not self.stopped and time.monotonic() < end:
            for task_id, p in list(self.procs.items()):
                if (code := p.poll()) is not None:
                    del self.procs[task_id]
                    self._ended(task_id, code)
            if not self.stopped:
                time.sleep(POLL_SECONDS)
        found, self.stopped = self.stopped, []
        return found

    def show(self, task_id: str) -> None:
        """Print what a child wrote since the last look, so that one console shows them all."""
        with contextlib.suppress(OSError), (self.folder(task_id) / "child.log").open("rb") as f:
            f.seek(self.shown.get(task_id, 0))
            for line in f:
                if not line.endswith(b"\n"):
                    break  # still being written
                self.shown[task_id] = self.shown.get(task_id, 0) + len(line)
                print(f"{task_id} | {line.decode(errors='replace').rstrip()}", flush=True)

    def _ended(self, task_id: str, code: int) -> None:
        """Sort a child that has stopped: done, paused, short of money, or crashed."""
        self.show(task_id)
        child = Run.load(self.folder(task_id))
        self._count(task_id, child)
        state = child.state
        if state.status == "paused" and state.spend_usd >= state.budget_usd:
            if round(self.budget() - self.state.spend_usd, 2) > 0:
                # Only its own share is used up. It goes on once there is money to give it.
                self._task(task_id).status = QUEUED
                self.e.run.save()
                return
            state.note = f"estimated spend reached ${self.budget():g}"
        if state.status in {"finished", "paused"}:
            self.stopped.append(Finished(task_id, child.dir, state.status, state.note))
        else:
            self.crashes[task_id] = n = self.crashes.get(task_id, 0) + 1
            self.e.run.event("child_crashed", id=task_id, code=code, times=n)
            if n <= RESTARTS:
                return self._launch(task_id)
            end = tail(child.dir / "child.log", 2000).strip()
            note = f"its process stopped {n} times, last with exit code {code}\n{end}"
            self.stopped.append(Finished(task_id, child.dir, "paused", note))

    def stop(self) -> None:
        """Stop every child and leave its folder ready to continue."""
        end_processes(self.folder(task_id) for task_id in self.procs)
        for task_id, p in self.procs.items():
            p.poll()  # lets go of the process
            if child := self._load(task_id):
                self._count(task_id, child)
        self.procs.clear()

    # -- money ---------------------------------------------------------------------------------

    def budget(self) -> float:
        return self.state.budget_usd or self.e.cfg.run_budget_usd

    def left(self) -> float:
        """What is not spent yet, and not promised to a running child either."""
        counted = self.state.children_usd
        promised = sum(max(0.0, self.budgets[i] - counted.get(i, 0.0)) for i in self.procs)
        return round(self.budget() - self.state.spend_usd - promised, 2)

    def _count(self, task_id: str, child: Run) -> None:
        """Add what a child spent since the last look. What was counted is saved with the sum."""
        spent, plan = child.state.spend_usd, child.state.plan_used
        new = spent - self.state.children_usd.get(task_id, 0.0)
        news = task_id in self.plan_seen and plan != self.plan_seen[task_id]
        if news:  # so the latest word counts, not that of a child that heard nothing since
            self.state.plan_used = {**self.state.plan_used, **plan}
            self.plan_seen[task_id] = dict(plan)
        if new:
            self.state.spend_usd += new
            self.state.children_usd[task_id] = spent
        if new or news:
            self.e.run.save()

    def _task(self, task_id: str) -> Task:
        return next(t for t in self.state.tasks if t.id == task_id)

    def _load(self, task_id: str) -> Run | None:
        folder = self.folder(task_id)
        return Run.load(folder) if (folder / "run.json").is_file() else None


def run_all(
    e: Engine,
    merge: Callable[[Engine, Task, Path], Merged],
    milestone: Callable[[Engine], Any] | None = None,
) -> None:
    """Build every task that can be built, several at a time, and merge them one by one.

    `milestone` is called after each merge, while other children carry on: they have their own
    copies. It may add tasks. Raises Paused when a person is needed, once nothing runs any more.
    """
    assert not e.run.state.parent, "a child builds its own task"
    children = Children(e)
    waiting: list[Finished] = []
    reason = ""
    try:
        children.recover()
        while True:
            e.standby.wait(e.run.event)
            if not reason:
                children.start_ready(e.run.state.tasks)
            if not children.running():
                break
            waiting = waiting or children.wait()
            if not waiting:
                continue
            child = waiting.pop(0)
            task = children._task(child.task_id)
            if child.status == "paused":
                reason = reason or f"{task.id}: {child.note}"
                task.status = QUEUED
                e.run.save()
                e.run.event("child_paused", id=task.id, reason=child.note[:400])
            elif settle(children, task, child.folder, merge) and milestone:
                milestone(e)
    finally:
        children.stop()
    if reason:
        raise Paused(reason)
    if e.run.next_task():  # it could start, so only money can have held it back
        raise Paused(f"estimated spend reached ${children.budget():g}")


def settle(
    children: Children, task: Task, folder: Path, merge: Callable[[Engine, Task, Path], Merged]
) -> bool:
    """Take over a finished child's task. True when its work is now in the parent's branch."""
    e, child = children.e, Run.load(folder)
    built = next(t for t in child.state.tasks if t.id == task.id)
    for name in RESULTS:
        setattr(task, name, getattr(built, name))
    if built.status != DONE:  # given up by the child, which should have told the owner
        task.status = NEEDS_HUMAN
        e.run.save()
        e.run.event("needs_human", id=task.id)
        alert(e, task)
        children.discard(task)
        return False
    merged = merge(e, task, folder)
    if merged.ok:  # and recorded by the merge, so that a crash here loses nothing
        e.run.event("done", id=task.id, attempts=task.attempts, commit=task.commit[:8])
        children.discard(task)
        return True
    task.merge_tries += 1
    if task.merge_tries <= 2:  # once beside the others, then alone on the latest code
        task.solo = task.merge_tries == 2
        children.hand_back(task, merged.problem)
        return False
    task.merge_tries = 0  # approving the run again gives it new tries
    children.keep_diff(task)
    give_up(e, task, f"its work passed alone but could not be merged:\n{merged.problem}")
    children.discard(task)
    return False


def alert(e: Engine, task: Task) -> None:
    """Tell the owner about a given-up task, if a crash came between giving up and telling."""
    if task.alerted:
        return
    try:
        alerts.stuck(e, task)
    except Exception as err:  # telling a person must never stop the run
        e.run.event("alert_failed", id=task.id, reason=repr(err)[:200])


def main(folder: Path) -> int:
    """The child's side: finish the one task in this folder."""
    from .runner import with_engine  # runner needs engine.py, which needs this module

    def stop(_signal: int, _frame: FrameType | None) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)  # a second one must not cut the clean-up off
        # Unwinds normally, so the session's cost is counted and containers are removed.
        raise SystemExit(143)

    signal.signal(signal.SIGTERM, stop)
    stop_with_parent()
    if not Run.load(folder).state.parent:
        raise SystemExit(f"{folder} is not a child run")
    return 0 if with_engine(folder, "execute") else 1


def stop_with_parent() -> None:
    """Have Linux send SIGTERM when the parent ends, even if it is killed."""
    pr_set_pdeathsig = 1
    ctypes.CDLL(None).prctl(pr_set_pdeathsig, signal.SIGTERM)
    parent = os.environ.get(PARENT)
    if parent and int(parent) != os.getppid():
        raise SystemExit("the parent run has stopped")  # before the line above took effect


def started(pid: int) -> str:
    """When a process began. Ids are used again, but not with the same start. Empty if it ended."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        fields = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()
    except OSError:
        return ""
    return "" if fields[0] == "Z" else f"{boot} {fields[19]}"


def end_processes(folders: Iterable[Path]) -> None:
    """End the children in these folders that still run, and never any other process."""
    alive: dict[int, str] = {}
    for file in [folder / "child.pid" for folder in folders]:
        with contextlib.suppress(OSError, ValueError):
            number, _, start = file.read_text().partition(" ")
            if start and started(int(number)) == start:
                alive[int(number)] = start
    for pid in alive:
        with contextlib.suppress(ProcessLookupError):
            os.kill(pid, signal.SIGTERM)
    end = time.monotonic() + STOP_SECONDS
    while alive := {pid: s for pid, s in alive.items() if started(pid) == s}:
        if time.monotonic() > end:
            for pid in alive:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(pid, signal.SIGKILL)
            return
        time.sleep(0.05)


def remove(folder: Path) -> None:
    """Delete a folder, also when a build made parts of it read-only. Follows no links."""
    for root, dirs, _ in os.walk(folder):
        for path in (Path(root, name) for name in dirs):
            if not path.is_symlink():
                path.chmod(0o700)
    if folder.is_dir():
        shutil.rmtree(folder)
