"""The gate: plain commands decide whether the work passes. No model has a say here.

They run in a room: a fresh folder with the committed files only, after a fresh install, and with
no network. So a file that git ignores, or a package that no manifest names, cannot help.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .config import Check, Config
from .repo import Repo, remove_tree
from .sandbox import Output, Room, Sandbox, Watch

REPORT_CHARS = 6000
ERROR = re.compile(
    r"^(?!.*\b(?:(?:0|no) (?:errors?|failures?|failed)|PASSED)\b)"
    r".*(?:\b(?:error|fail(?:ed|ure)?|exception|traceback|fatal|panic)\b|(?-i:\w(?:Error|Exception)\b))",
    re.IGNORECASE | re.MULTILINE,
)


@dataclass
class Result:
    check: Check
    out: Output

    @property
    def passed(self) -> bool:
        return self.out.code == 0 and not self.out.ended

    @property
    def how(self) -> str:
        if self.out.ended:  # first, because stopping a container also gives exit code 137
            return f"stopped: {self.out.ended}"
        if self.out.code == 137:
            return "killed for using too much memory, exit code 137"
        return "passed" if self.passed else f"exit code {self.out.code}"


@dataclass
class Verdict:
    results: list[Result] = field(default_factory=list)

    @property
    def failures(self) -> list[Result]:
        return [r for r in self.results if not r.passed]

    def report(self, limit: int = REPORT_CHARS) -> str:
        """What failed and how. Short logs stay whole, and long ones share the room that is left.

        Cutting the joined text instead would lose a type error between two long test logs.
        """
        found = self.failures
        heads = [
            f"$ {r.check.run[:500]}\n({r.check.name}: {r.how}; all of it is in "
            f"/checks/{r.check.name}.log)\n" for r in found
        ]  # fmt: skip
        logs = [re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", r.out.text).strip() for r in found]
        left, waiting = limit, len(logs)
        for i in sorted(range(len(logs)), key=lambda i: len(logs[i])):
            logs[i] = shorten(logs[i], left // waiting)
            left -= len(logs[i])
            waiting -= 1
        return "\n\n".join(h + log for h, log in zip(heads, logs, strict=True))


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


def install(cfg: Config, sandbox: Sandbox, room: Room, log: Path, watch: Watch) -> Result:
    """Run the project's setup commands, with the packages in a folder of their own."""
    script = "set -e\n" + "\n".join(cfg.setup)
    out = sandbox.setup(script, room, log, watch) if cfg.setup else Output(0, "")
    return Result(Check("setup", "\n".join(cfg.setup)), out)


def fresh_room(repo: Repo) -> Room:
    room = Room(repo.dir / "room", repo.dir / "deps" / "room")
    for folder in (room.work, room.deps):
        remove_tree(folder)
        folder.mkdir()
    repo.export("HEAD", room.work)
    return room


def check(cfg: Config, sandbox: Sandbox, repo: Repo, logs: Path, watch: Watch) -> Verdict:
    """Every check on the last commit, one after the other, as a CI job would run them."""
    room = fresh_room(repo)
    first = install(cfg, sandbox, room, logs / "setup.log", watch)
    verdict = Verdict([first])
    if first.passed:  # without its packages, everything else would only fail in a confusing way
        for c in cfg.checks:
            out = sandbox.check(c.run, room, logs / f"{c.name}.log", watch)
            verdict.results.append(Result(c, out))
    return verdict
