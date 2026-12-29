"""A fake model and a fake sandbox, so the whole loop runs in seconds with no Docker or network."""

import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agentic_harness import alerts
from agentic_harness.claude import Answer, Session
from agentic_harness.config import parse
from agentic_harness.engine import Engine
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import Output
from agentic_harness.scout import NoScout
from agentic_harness.standby import Standby
from agentic_harness.state import Run, RunState, Task

CONFIG = f"""
[gate]
[[gate.checks]]
name = "all"
run = "{sys.executable} -B -m pytest -q -p no:cacheprovider"
[[gate.acceptance]]
pattern = "test_*.py"
run = "{sys.executable} -B -m pytest -q -p no:cacheprovider {{files}}"
"""


class LocalSandbox:
    """Runs checks straight on this machine. Only for tests."""

    def __init__(self, work: Path):
        self.work = work

    def check(
        self, script: str, log: Path, *, work: Path | None = None, minutes: float | None = None
    ) -> Output:
        p = subprocess.run(
            script, shell=True, cwd=work or self.work, capture_output=True, text=True,
            executable="/bin/bash",
        )  # fmt: skip
        return Output(p.returncode, p.stdout + p.stderr)

    setup = check


class FakeAgent:
    """Plays every role from a script: one function per expected session."""

    def __init__(self, work: Path):
        self.work = work
        self.script: list[tuple[str, Callable[[Path], object]]] = []
        self.prompts: list[tuple[str, str]] = []
        self.sessions: list[Session | None] = []

    def then(self, role: str, act: Callable[[Path], object]) -> "FakeAgent":
        self.script.append((role, act))
        return self

    def ask(self, role, prompt, schema, log, *, writable, session=None):  # type: ignore[no-untyped-def]
        if role.name == "diagnoser" and [r for r, _ in self.script[:1]] != ["diagnoser"]:
            return Answer(None, "not scripted")  # only the tests of alerts care about it
        assert self.script, f"unexpected session: {role.name}"
        expected, act = self.script.pop(0)
        assert role.name == expected
        self.prompts.append((role.name, prompt))
        self.sessions.append(session)
        if session:
            (session.folder / "-work").mkdir(exist_ok=True)
            (session.folder / "-work" / f"{session.id}.jsonl").touch()
        result = act(self.work)
        if isinstance(result, Answer):
            return result
        data = {"summary": "ok", "test_problem": "", "findings": []}
        return Answer({**data, **(result if isinstance(result, dict) else {})}, "", 1.0)


def write(**files: str) -> Callable[[Path], object]:
    def act(work: Path) -> None:
        for name, text in files.items():
            (work / f"{name}.py").write_text(text)

    return act


@pytest.fixture(autouse=True)
def no_real_alerts(monkeypatch: pytest.MonkeyPatch) -> None:
    """A stuck task in a test must not reach the owner's own Discord channel."""

    def refuse(*_: object) -> None:
        raise OSError("tests do not send alerts")

    monkeypatch.setattr(alerts, "webhook", lambda: "")
    monkeypatch.setattr(alerts, "post", refuse)


@pytest.fixture(autouse=True)
def own_scout_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Without this a test waits for real runs on this machine that use the local model."""
    monkeypatch.setattr("agentic_harness.scout.LOCK", tmp_path / "scout.lock")


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    (path / "test_base.py").write_text("def test_base():\n    assert True\n")
    (path / "AGENTS.md").write_text("Use plain functions.\n")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "start", cwd=path)
    return path


def task(ident: str, *after: str) -> Task:
    return Task(
        id=ident, title=f"Add {ident}", description="d", depends_on=list(after),
        files=[f"{ident}.py"], acceptance=[f"test_{ident}.py"], criteria=["works"],
    )  # fmt: skip


@pytest.fixture
def make(tmp_path: Path, source: Path):  # type: ignore[no-untyped-def]
    def build(*tasks: Task, config: str = CONFIG, **options: object) -> tuple[Engine, FakeAgent]:
        folder = tmp_path / "run"
        base = git("rev-parse", "HEAD", cwd=source).strip()
        state = RunState(id="r", source=str(source), base=base, branch="harness/r")
        state.tasks = list(tasks)
        run = Run.create(folder, state, "Build a thing.", config)
        repo = Repo.copy(source, folder, base, state.branch)
        agent = FakeAgent(repo.work)
        engine = Engine(
            parse(config), run, repo, LocalSandbox(repo.work), agent, NoScout(),
            options.pop("standby", Standby(None)), sleep=lambda _: None,  # type: ignore[arg-type]
        )  # fmt: skip
        return engine, agent

    return build
