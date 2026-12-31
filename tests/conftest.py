"""A fake model and a fake sandbox, so the whole loop runs in seconds with no Docker or network."""

import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from agentic_harness.claude import Ask
from agentic_harness.config import parse
from agentic_harness.engine import Engine
from agentic_harness.meter import Meter
from agentic_harness.repo import Repo, git
from agentic_harness.sandbox import Mounts, Output, Room, Watch
from agentic_harness.state import Run, RunState

CONFIG = f"""
[[gate.checks]]
name = "tests"
run = "{sys.executable} -B -m pytest -q -p no:cacheprovider"
"""


class LocalSandbox:
    """Runs setups and checks straight on this machine. Only for tests."""

    def check(self, script: str, room: Room, log: Path, watch: Watch) -> Output:
        p = subprocess.run(
            script, shell=True, cwd=room.work, capture_output=True, text=True,
            executable="/bin/bash",
        )  # fmt: skip
        log.write_text(p.stdout + p.stderr)
        return Output(p.returncode, p.stdout + p.stderr)

    setup = check


Act = Callable[[Path], object]


class FakeAgent:
    """Plays the lead and the reviewer from a script: one function per expected session."""

    def __init__(self) -> None:
        self.script: list[tuple[str, Act]] = []
        self.asked: list[tuple[str, Ask, Room, Mounts]] = []

    def then(self, who: str, act: Act) -> "FakeAgent":
        self.script.append((who, act))
        return self

    def ask(self, ask: Ask, room: Room, mounts: Mounts, watch: Watch) -> dict[str, object]:
        who = "lead" if mounts.write else "reviewer"
        assert self.script, f"unexpected session: {who}, told: {ask.prompt[:300]}"
        expected, act = self.script.pop(0)
        assert who == expected
        self.asked.append((who, ask, room, mounts))
        say(mounts.sessions, ask.session)
        result = act(room.work)
        if isinstance(result, Exception):
            raise result
        given = result if isinstance(result, dict) else {}
        return {"summary": "all of it works", "findings": [], **given}

    @property
    def prompts(self) -> list[str]:
        return [ask.prompt for _, ask, _, _ in self.asked]


def say(sessions: Path, session: str, model: str = "claude-opus-5-6", **usage: int) -> None:
    """Add one message to a transcript, as Claude Code would."""
    path = sessions / "-work" / f"{session}.jsonl"
    path.parent.mkdir(exist_ok=True)
    count = len(path.read_text().splitlines()) if path.exists() else 0
    message = {"id": f"{session}-{count}", "model": model, "usage": usage or {"output_tokens": 50}}
    with path.open("a") as f:
        f.write(json.dumps({"type": "assistant", "message": message}) + "\n")


def write(**files: str) -> Act:
    def act(work: Path) -> None:
        for name, text in files.items():
            (work / f"{name}.py").write_text(text)

    return act


@pytest.fixture
def source(tmp_path: Path) -> Path:
    path = tmp_path / "source"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    (path / "test_base.py").write_text("def test_base():\n    assert True\n")
    (path / ".gitignore").write_text("*.local\n")
    git("add", "-A", cwd=path)
    git("commit", "-q", "-m", "start", cwd=path)
    return path


@pytest.fixture
def make(tmp_path: Path, source: Path):  # type: ignore[no-untyped-def]
    def build(config: str = "", **options: object) -> tuple[Engine, FakeAgent]:
        folder = tmp_path / "run"
        if folder.exists():  # go on with it, as a new process would
            run = Run.load(folder)
        else:
            base = git("rev-parse", "HEAD", cwd=source).strip()
            state = RunState("r", str(source), base, "harness/r")
            run = Run.create(folder, state, {"design.md": "Build a thing."}, CONFIG + config)
            Repo.copy(source, folder, base, state.branch)
        agent = FakeAgent()
        engine = Engine(
            parse(CONFIG + config), run, Repo(folder), LocalSandbox(), agent,
            Meter(folder / "sessions"), sleep=lambda _: None, **options,  # type: ignore[arg-type]
        )  # fmt: skip
        return engine, agent

    return build
