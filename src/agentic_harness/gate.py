"""The gate: plain commands decide whether a task passes. No model has a say here.

With `parallel_checks` above 1, commands run side by side, and each gets a copy of work/ of its
own. Sharing the folder is not safe: checks write reports, caches and builds, and one that reads
such a file half written would fail, or pass, by chance. A copy holds everything, also what git
ignores, because a project's installed packages can be there. So a check never sees what another
check wrote: one that needs a build has to make it itself, in the same command.
"""

from __future__ import annotations

import contextlib
import fcntl
import re
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from fnmatch import fnmatch
from pathlib import Path
from typing import Any

from . import app
from .config import Check, Config
from .context import FAILURE_CHARS
from .network import SandboxError
from .repo import Repo
from .sandbox import Output, Sandbox
from .state import Run, Task

FILES_BYTES = 50_000  # of file names in one command; Linux stops at 128 KiB for one argument
ERROR = re.compile(
    r"^(?!.*\b(?:(?:0|no) (?:errors?|failures?|failed)|PASSED)\b)"
    r".*(?:\b(?:error|fail(?:ed|ure)?|exception|traceback|fatal|panic)\b|(?-i:\w(?:Error|Exception)\b))",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass
class Failure:
    name: str  # the check's name in the settings, or accept0, accept1... for the task's own tests
    command: str
    out: Output

    @property
    def how(self) -> str:
        if self.out.timed_out:  # first, because stopping a container also gives exit code 137
            return "ran out of time and was stopped"
        if self.out.code == 137:
            return "killed because it ran out of memory, exit code 137"
        return f"exit code {self.out.code}"


@dataclass
class Verdict:
    failures: list[Failure] = field(default_factory=list)
    own_seconds: float = 0.0  # what the task's own tests took

    @property
    def passed(self) -> bool:
        return not self.failures

    @property
    def timed_out(self) -> bool:
        return any(f.out.timed_out for f in self.failures)

    def names(self) -> list[str]:
        return [f.name for f in self.failures]

    def report(self, limit: int = FAILURE_CHARS) -> str:
        """What failed and how. Short logs stay whole, and long ones share the room that is left.

        Cutting the joined text instead would lose a type error between two long test logs.
        """
        if not self.failures:
            return ""
        room = max(60, limit // (6 * len(self.failures)))
        heads = [f"$ {clip(f.command, room)}\n({f.name}: {f.how})\n" for f in self.failures]
        logs = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", f.out.text).strip() for f in self.failures]
        left = limit - sum(len(h) + 2 for h in heads)
        waiting = len(logs)
        for i in sorted(range(len(logs)), key=lambda i: len(logs[i])):
            logs[i] = shorten(logs[i], max(0, left // waiting))
            left -= len(logs[i])
            waiting -= 1
        return "\n\n".join(h + log for h, log in zip(heads, logs, strict=True))


def clip(text: str, size: int) -> str:
    return text if len(text) <= size else text[: size - 4] + " ..."


def shorten(log: str, size: int) -> str:
    """Keep the first error and the end, which matter most."""
    if len(log) <= size:
        return log
    gap = "\n[... cut ...]\n"
    half = (size - 2 * len(gap)) // 2
    if half < 40:
        return log[len(log) - size :]
    error = ERROR.search(log)
    start = error.start() if error else 0
    if start >= len(log) - 2 * half:  # the first error is already part of the end
        return gap + log[-(size - len(gap)) :]
    return f"{gap if start else ''}{log[start : start + half]}{gap}{log[-half:]}"


def commands_for(cfg: Config, paths: list[str]) -> list[tuple[str, list[str]]]:
    """Commands that run these test files, each with its files.

    One per matching rule, so Python and TypeScript tests each get their own runner, or more when
    the list of files is too long for one.
    """
    groups: dict[str, list[list[str]]] = {}
    for path in dict.fromkeys(paths):
        for rule in cfg.acceptance:
            if fnmatch(path, rule.pattern):
                chunks = groups.setdefault(rule.run, [[]])
                if chunks[-1] and len(shlex.join([*chunks[-1], path]).encode()) > FILES_BYTES:
                    chunks.append([])
                chunks[-1].append(path)
                break
    return [
        (run.replace("{files}", shlex.join(files)), files)
        for run, chunks in groups.items()
        for files in chunks
    ]


def acceptance_commands(cfg: Config, task: Task) -> list[str]:
    return [command for command, _ in commands_for(cfg, task.acceptance)]


def checks_for(cfg: Config, task: Task, changed: list[str] | None) -> list[Check]:
    """The checks that these changes call for. All of them when the list is not known."""
    patterns = [p for c in cfg.checks for p in c.paths]
    if changed is None or not all(any(fnmatch(f, p) for p in patterns) for f in changed):
        return list(cfg.checks)  # the settings did not foresee one of these files
    # The task's tests were committed before the build, so `changed` does not list them.
    files = [*changed, *task.acceptance, *task.borrowed]
    return [
        c for c in cfg.checks if not c.paths or any(fnmatch(f, p) for f in files for p in c.paths)
    ]


def copy_tree(source: Path, target: Path) -> bool:
    """Copy a folder that containers write to. `cp -a` copies a link as a link."""
    cmd = ["cp", "-a", "--reflink=auto", "--", f"{source}/.", str(target)]
    return subprocess.run(cmd, capture_output=True).returncode == 0


def remove_tree(folder: Path) -> None:
    """Remove a folder, also when a check took away the right to write in it."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():
        subprocess.run(["chmod", "-R", "u+rwX", "--", str(folder)], capture_output=True)
        shutil.rmtree(folder, ignore_errors=True)


@dataclass
class Job:
    name: str
    command: str
    browser: bool = False
    counts: bool = True
    app: bool = False  # runs with the project's app beside it
    proves: Task | None = None  # the task whose browser cases must leave a screenshot
    missing: set[str] = field(default_factory=set)  # those of its cases that left none
    minutes: float | None = None  # less time than the settings give


def no_screenshots(ids: list[str]) -> Failure:
    folder = f"/work/{'/'.join(app.SHOTS)}"
    text = (
        "The tests passed, but these browser cases saved no screenshot, so nothing shows that they "
        f"ran: {', '.join(ids)}. A test that is skipped saves none. Each case saves "
        f"{folder}/<case id>.png as its last step."
    )
    return Failure("screenshots", f"ls {folder}", Output(1, text))


def passes(out: Output) -> bool:
    return out.code == 0 and not out.timed_out


class Gate:
    def __init__(self, cfg: Config, run: Run, repo: Repo, sandbox: Sandbox):
        self.cfg, self.run, self.repo, self.sandbox = cfg, run, repo, sandbox
        self.clock = time.monotonic

    def baseline(self) -> None:
        """Find the checks that already fail, so the run is not blamed for them."""
        if self.run.state.baseline_failing is not None:
            return
        jobs = [Job(c.name, c.run, c.browser) for c in self.cfg.checks]
        outs = self._run(jobs, "baseline", after=self.repo.discard)
        failing = [job.name for job, out in zip(jobs, outs, strict=True) if not passes(out)]
        self.run.state.baseline_failing = failing
        self.run.save()
        self.run.event("baseline", failing=",".join(failing) or "none")

    def check(self, task: Task, label: str, changed: list[str] | None = None) -> Verdict:
        """Run the task's tests and the project's checks on what is in work/.

        `changed` lists the changed files, and leaves out checks whose `paths` match none of them.
        A check that failed at the start runs without counting. Once it passes in a gate that
        passes, it counts from the next gate on. In a gate that fails it proves nothing, because
        that code may be thrown away.
        """
        off = set(self.run.state.baseline_failing or [])
        jobs = own = self._tests([task], "accept")
        shown = set(app.browser_cases(task)) if self.cfg.app_start else set()
        if shown:
            app.clear_shots(self.repo.work, self.run.dir, task)
            for job in jobs:
                job.proves = task
        checks = [
            Job(c.name, c.run, c.browser, counts=c.name not in off)
            for c in checks_for(self.cfg, task, changed)
        ]
        # Those that do not count go last, so that their files cannot help or hurt the others.
        jobs = own + sorted(checks, key=lambda job: not job.counts)
        outs = self._run(jobs, label)
        verdict = self._verdict(jobs, outs)
        verdict.own_seconds = sum(out.seconds for out in outs[: len(own)])
        if shown and all(passes(out) for job, out in zip(jobs, outs, strict=True) if job.proves):
            missing = shown.intersection(*(job.missing for job in jobs if job.proves))
            if missing:
                verdict.failures.append(no_screenshots(sorted(missing)))
        if verdict.passed:
            uncounted = [(j.name, out) for j, out in zip(jobs, outs, strict=True) if not j.counts]
            still = {name for name, out in uncounted if not passes(out)}
            back = {name for name, _ in uncounted} - still
            if back:
                self.run.state.baseline_failing = sorted(off - back)
                self.run.save()
            for name in sorted(back):
                self.run.event("check_back_on", check=name)
        return verdict

    def try_tests(
        self, task: Task, label: str, minutes: float | None = None
    ) -> list[tuple[str, Output]]:
        """Run only the task's own tests. Returns each command with its output."""
        jobs = self._tests([task], "accept")
        for job in jobs:
            job.minutes = minutes
        return list(zip([job.command for job in jobs], self._run(jobs, label), strict=True))

    def finished_tests(self, tasks: list[Task], label: str) -> Verdict:
        """Run the tests of all these finished tasks again, on the committed code."""
        jobs = self._tests(tasks, "finished")
        verdict = self._verdict(jobs, self._run(jobs, label))
        self.repo.tidy()
        return verdict

    def _tests(self, tasks: list[Task], name: str) -> list[Job]:
        """Jobs for the tasks' own tests. Those of a task with a browser case use a browser."""
        shown = [t for t in tasks if any(c.how == "browser" for c in t.cases)]
        browser = {p for t in shown for p in t.acceptance}
        commands = commands_for(self.cfg, [p for t in tasks for p in t.acceptance])
        jobs = []
        for i, (command, files) in enumerate(commands):
            shows = not browser.isdisjoint(files)
            jobs.append(
                Job(f"{name}{i}", command, browser=shows, app=shows and bool(self.cfg.app_start))
            )
        return jobs

    def _verdict(self, jobs: list[Job], outs: list[Output]) -> Verdict:
        return Verdict(
            [
                Failure(job.name, job.command, out)
                for job, out in zip(jobs, outs, strict=True)
                if job.counts and not passes(out)
            ]
        )

    # -- running -----------------------------------------------------------------------------

    def _run(
        self, jobs: list[Job], label: str, after: Callable[[], None] = lambda: None
    ) -> list[Output]:
        """Run every job and return the outputs in the same order. `after` tidies work/."""
        done: dict[int, Output] = {}
        if self.cfg.parallel_checks > 1 and jobs:
            done = self._side_by_side(jobs, label)
            if len(done) < len(jobs):  # a full disk, or a file that nobody may read
                self.run.event("checks_not_copied", running_alone=len(jobs) - len(done))
        for i, job in enumerate(jobs):
            if i not in done:
                done[i] = self._one(job, label, threading.Event())
                after()
        return [done[i] for i in range(len(jobs))]

    def _side_by_side(self, jobs: list[Job], label: str) -> dict[int, Output]:
        """Run each job in a copy of work/. A job that could not get one is left out."""
        copies = self.run.dir / "checks"
        remove_tree(copies)  # what a crash left behind
        try:
            copies.mkdir()
        except OSError:  # such as a full disk
            return {}
        done: dict[int, Output] = {}
        errors: list[Exception] = []
        stop = threading.Event()

        def work(lane: list[int]) -> None:
            for i in lane:
                if stop.is_set():
                    return
                folder = copies / str(i)
                try:
                    # A stop during the copy must not start a container that nobody would remove.
                    if copy_tree(self.repo.work, folder) and not stop.is_set():
                        done[i] = self._one(jobs[i], label, stop, work=folder)
                except Exception as e:
                    errors.append(e)
                    stop.set()
                finally:
                    remove_tree(folder)

        # Browser jobs share one lane: waiting for each other, they would only hold up the rest.
        browser = [i for i, job in enumerate(jobs) if job.browser]
        lanes = [browser] if browser else []
        lanes += [[i] for i, job in enumerate(jobs) if not job.browser]
        pool = ThreadPoolExecutor(self.cfg.parallel_checks)
        try:
            for lane in [pool.submit(work, lane) for lane in lanes]:
                lane.result()
        except BaseException:
            # The harness is being stopped. Waiting here would keep it from removing the
            # containers that these threads wait for.
            stop.set()
            pool.shutdown(wait=False, cancel_futures=True)
            raise
        pool.shutdown()
        if errors:
            raise errors[0]
        return done

    def _one(self, job: Job, label: str, stop: threading.Event, **where: Any) -> Output:
        log = self.run.dir / "logs" / f"{label}-{job.name}.log"
        with self._browser_turn(stop) if job.browser else contextlib.nullcontext():
            command = app.wrap(self.cfg, job.command) if job.app else job.command
            limit: dict[str, Any] = {"minutes": job.minutes} if job.minutes else {}
            start = self.clock()
            out = self.sandbox.check(command, log, **where, **limit)
            out.seconds = self.clock() - start
        if job.proves:
            work = where.get("work", self.repo.work)
            job.missing = set(app.collect_shots(work, self.run.dir, job.proves))
        return out

    @property
    def browser_lock(self) -> Path:
        """In the folder that holds all runs, so that a child run finds the same file."""
        top = self.run.dir
        while top.parent.name == "children":
            top = top.parent.parent
        return top.parent / "browser.lock"

    @contextlib.contextmanager
    def _browser_turn(self, stop: threading.Event) -> Iterator[None]:
        """One browser at a time on this machine: two would use up its memory.

        Every caller opens the file for itself, so the lock also holds between threads.
        """
        with self.browser_lock.open("w") as f:
            while True:
                try:
                    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if stop.wait(0.3):
                        raise SandboxError("stopped while waiting for the browser") from None
            yield
