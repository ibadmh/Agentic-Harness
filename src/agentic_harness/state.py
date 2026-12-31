"""Everything a run knows, kept on disk so that a crash or a restart loses nothing.

A run is a folder:

    run.json        where the loop is, and what the checks and the review said
    config.toml     the project's settings, frozen when the run began
    brief/          what the person asked for; sessions see it at /brief
    notes/          the lead's own notes, at /notes
    git/  work/     the project: history and files are kept apart (see repo.py)
    room/           the fresh copy that the checks run on
    deps/           installed packages, one folder for the session and one for the checks
    checks/         the full output of the last checks; the lead reads it at /checks
    sessions/       Claude Code's transcripts, to go on from and to count the cost
    prompts/ logs/  exactly what each session was told, and all it printed
    events.jsonl    a log of everything that happened
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

FOLDERS = ("brief", "notes", "checks", "deps", "sessions", "prompts", "logs")


@dataclass
class RunState:
    id: str
    source: str
    base: str
    branch: str
    status: str = "running"  # running, paused (needs a person), finished, or failed its checks
    note: str = ""  # why it paused or failed
    stage: str = "install"  # install, build, check, review
    todo: str = ""  # what the lead has to repair; empty for the first build
    session: str = ""  # the lead's session id
    setup_problem: str = ""
    repairs: int = 0
    reviews: int = 0
    budget_usd: float = 0.0  # replaces the setting
    summary: str = ""
    review: str = ""
    checks: list[dict[str, Any]] = field(default_factory=list)  # name, how, seconds, passed
    findings: list[dict[str, Any]] = field(default_factory=list)
    spend: dict[str, float] = field(default_factory=dict)  # dollars by model
    seconds: float = 0.0  # that sessions ran
    frozen: float = 0.0  # that they stood still, for standby or the plan's limit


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
    def create(cls, folder: Path, state: RunState, brief: dict[str, str], config: str) -> Run:
        folder.mkdir(parents=True)
        for sub in FOLDERS:
            (folder / sub).mkdir()
        for name, text in brief.items():
            (folder / "brief" / name).write_text(text, encoding="utf-8")
        (folder / "config.toml").write_text(config, encoding="utf-8")
        run = cls(folder, state)
        run.save()
        return run

    @classmethod
    def load(cls, folder: Path) -> Run:
        data = json.loads((folder / "run.json").read_text(encoding="utf-8"))
        return cls(folder, RunState(**data))

    def save(self) -> None:
        write_atomic(self.dir / "run.json", json.dumps(asdict(self.state), indent=2) + "\n")

    def event(self, kind: str, **data: Any) -> None:
        line = {"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": kind, **data}
        with (self.dir / "events.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")
        detail = " ".join(f"{k}={v}" for k, v in data.items())
        print(f"[{line['at'][11:19]}] {kind} {detail}", flush=True)
