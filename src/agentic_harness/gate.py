"""The gate: plain commands decide whether a task passes. No model has a say here."""

from __future__ import annotations

import fnmatch
import hashlib
import shlex
from dataclasses import dataclass, field

from .config import Config
from .repo import Repo
from .sandbox import Output, Sandbox
from .state import Run, Task


@dataclass
class Verdict:
    failures: list[tuple[str, Output]] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.failures

    def report(self) -> str:
        parts = []
        for command, out in self.failures:
            how = "ran out of time" if out.timed_out else f"exit code {out.code}"
            parts.append(f"$ {command}\n({how})\n{out.text.strip()}")
        return "\n\n".join(parts)


def acceptance_commands(cfg: Config, task: Task) -> list[str]:
    """One command per matching rule, so Python and TypeScript tests each get their own runner."""
    groups: dict[str, list[str]] = {}
    for path in task.acceptance:
        for rule in cfg.acceptance:
            if fnmatch.fnmatch(path, rule.pattern):
                groups.setdefault(rule.run, []).append(path)
                break
    return [r.replace("{files}", shlex.join(files)) for r, files in groups.items()]


class Gate:
    def __init__(self, cfg: Config, run: Run, repo: Repo, sandbox: Sandbox):
        self.cfg, self.run, self.repo, self.sandbox = cfg, run, repo, sandbox

    def install(self) -> str:
        """Install dependencies when their manifest changed. Returns the error, or nothing."""
        if not self.cfg.setup:
            return ""
        digest = hashlib.sha256("\n".join(self.cfg.setup).encode())
        for name in self.cfg.setup_inputs:
            path = self.repo.work / name
            digest.update(name.encode())
            digest.update(path.read_bytes() if path.is_file() else b"-")
        if digest.hexdigest() == self.run.state.setup_hash:
            return ""
        self.run.event("setup")
        script = "set -e\n" + "\n".join(self.cfg.setup)
        out = self.sandbox.setup(script, self.run.dir / "logs" / "setup.log")
        if out.code != 0 or out.timed_out:
            return f"installing dependencies failed (exit {out.code})\n{out.text[-6000:]}"
        self.run.state.setup_hash = digest.hexdigest()
        self.run.save()
        return ""

    def baseline(self) -> None:
        """Find the checks that already fail, so the run is not blamed for them."""
        if self.run.state.baseline_failing is not None:
            return
        failing = []
        for check in self.cfg.checks:
            log = self.run.dir / "logs" / f"baseline-{check.name}.log"
            out = self.sandbox.check(check.run, log)
            self.repo.discard()
            if out.code != 0 or out.timed_out:
                failing.append(check.name)
        self.run.state.baseline_failing = failing
        self.run.save()
        self.run.event("baseline", failing=",".join(failing) or "none")

    def check(self, task: Task, label: str) -> Verdict:
        verdict = Verdict()
        jobs = [(f"accept{i}", c) for i, c in enumerate(acceptance_commands(self.cfg, task))]
        skip = set(self.run.state.baseline_failing or [])
        jobs += [(c.name, c.run) for c in self.cfg.checks if c.name not in skip]
        for name, command in jobs:
            out = self.sandbox.check(command, self.run.dir / "logs" / f"{label}-{name}.log")
            if out.code != 0 or out.timed_out:
                verdict.failures.append((command, out))
        return verdict
