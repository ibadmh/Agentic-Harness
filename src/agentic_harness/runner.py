"""Finding runs and settings on this machine, and putting an engine together for one run."""

from __future__ import annotations

import fcntl
import os
import sys
from functools import partial
from pathlib import Path

from .claude import ClaudeCode
from .config import Config, parse
from .engine import Engine
from .network import SECRETS, SandboxError
from .planning import plan, plan_text
from .repo import GitError, Repo
from .sandbox import DockerSandbox
from .scout import make_scout
from .sessions import Paused, answer_question
from .standby import Standby
from .state import Run


def home() -> Path:
    return Path(os.environ.get("AGENTIC_HARNESS_HOME", "~/.agentic-harness")).expanduser()


def settings(project: Path | None) -> Config:
    machine = home() / "config.toml"
    return parse(
        project.read_text(encoding="utf-8") if project else "",
        machine.read_text(encoding="utf-8") if machine.is_file() else "",
    )


def secrets() -> dict[str, str]:
    """The Claude sign-in, from the environment or from a file only its owner can read."""
    found = {k: os.environ[k] for k in SECRETS if os.environ.get(k)}
    path = home() / "credentials"
    if path.is_file():
        if path.stat().st_mode & 0o077:
            raise SystemExit(f"{path} is readable by others. Fix it with: chmod 600 {path}")
        for line in path.read_text().splitlines():
            key, _, value = line.partition("=")
            if key.strip() in SECRETS and value.strip():
                found.setdefault(key.strip(), value.strip())
    return dict(list(found.items())[:1])  # one sign-in is enough; the plan's token comes first


def runs() -> list[Path]:
    folder = home() / "runs"
    return sorted(p.parent for p in folder.glob("*/run.json")) if folder.is_dir() else []


def find(name: str | None) -> Path:
    all_runs = runs()
    if name is None and all_runs:
        return all_runs[-1]
    for path in all_runs:
        if path.name == name:
            return path
    raise SystemExit(f"no such run: {name}" if name else "there are no runs yet")


def lock() -> object:
    """Only one harness process works at a time: the PC has memory for one container."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    handle = (home() / "lock").open("w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        raise SystemExit("another harness process is already working") from None
    return handle


def with_engine(folder: Path, action: str) -> bool:
    """Open a run, do one thing with it, and record why if it had to stop."""
    run = Run.load(folder)
    cfg = settings(folder / "config.toml")
    login = secrets()
    if not login:
        raise SystemExit(f"no Claude sign-in found; see README.md, or run: {sys.argv[0]} doctor")
    standby = Standby(cfg.standby_file)
    sandbox = DockerSandbox(cfg, folder, standby, login)
    standby.wait(run.event)
    try:
        with sandbox.running():
            scout = make_scout(cfg)
            has_plan = "CLAUDE_CODE_OAUTH_TOKEN" in login
            agent = ClaudeCode(sandbox, internet=cfg.internet == "open", plan=has_plan)
            engine = Engine(cfg, run, Repo(folder), sandbox, agent, scout, standby)
            if cfg.roles["scout"].provider != "none":
                sandbox.on_question = partial(answer_question, engine)
            if action == "plan":
                differences = plan(engine)
                (folder / "plan.md").write_text(plan_text(run, differences), encoding="utf-8")
            else:
                engine.execute()
        return True
    except (Paused, SandboxError, GitError) as e:
        if action != "plan":
            run.state.status = "paused"
        run.state.note = str(e)[:4000]
        run.save()
        run.event("paused", reason=str(e)[:400])
        return False
