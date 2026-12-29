"""Finding runs and settings on this machine, and putting an engine together for one run."""

from __future__ import annotations

import contextlib
import fcntl
import os
import sys
from collections.abc import Iterator
from functools import partial
from pathlib import Path

from .claude import ClaudeCode
from .config import Config, ConfigError, parse
from .engine import Engine
from .network import SECRETS, SandboxError
from .planning import plan, plan_text
from .repo import GitError, Repo
from .sandbox import DockerSandbox
from .scout import make_scout
from .sessions import Paused, answer_question
from .standby import Standby
from .state import Run, write_atomic


def home() -> Path:
    return Path(os.environ.get("AGENTIC_HARNESS_HOME", "~/.agentic-harness")).expanduser()


def settings(project: Path | None) -> Config:
    machine = home() / "config.toml"
    return parse(
        project.read_text(encoding="utf-8") if project else "",
        machine.read_text(encoding="utf-8") if machine.is_file() else "",
    )


def stored() -> dict[str, str]:
    """The NAME=value lines of the credentials file, which only its owner may read."""
    path = home() / "credentials"
    if not path.is_file():
        return {}
    if path.stat().st_mode & 0o077:
        raise ConfigError(f"{path} is readable by others. Fix it with: chmod 600 {path}")
    found: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        key, _, value = line.partition("=")
        if value.strip():
            found.setdefault(key.strip(), value.strip())
    return found


def save_credential(name: str, value: str) -> Path:
    """Set one line of the credentials file and leave every other line as it is."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    path = home() / "credentials"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    mine = [i for i, line in enumerate(lines) if line.partition("=")[0].strip() == name]
    lines = [line for i, line in enumerate(lines) if i not in mine]
    lines.insert(mine[0] if mine else len(lines), f"{name}={value}")
    write_atomic(path, "\n".join(lines) + "\n")  # its temporary file starts as mode 0600
    return path


def secrets() -> dict[str, str]:
    """The one Claude sign-in to use.

    A plan's token always wins. An API key left in the shell would otherwise switch a run to
    per-token billing without a word.
    """
    plan_token, api_key = SECRETS
    file = stored()
    for name, value in (
        (plan_token, os.environ.get(plan_token)),
        (plan_token, file.get(plan_token)),
        (api_key, file.get(api_key)),
        (api_key, os.environ.get(api_key)),
    ):
        if value:
            return {name: value}
    return {}


def billing_note(login: dict[str, str]) -> str:
    """What to tell a person who is about to pay per token. Empty with a plan's sign-in."""
    if "ANTHROPIC_API_KEY" not in login:
        return ""
    return "note: using ANTHROPIC_API_KEY, so every session is billed per token, not to a plan"


def webhook() -> str:
    """The Discord address for alerts, or nothing. Whoever has it can post, so never print it."""
    return os.environ.get("DISCORD_WEBHOOK_URL") or stored().get("DISCORD_WEBHOOK_URL", "")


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


@contextlib.contextmanager
def opened(run: Run, login: dict[str, str]) -> Iterator[Engine]:
    """An engine for this run, with its containers cleared away at the end."""
    cfg = settings(run.dir / "config.toml")
    standby = Standby(cfg.standby_file)
    sandbox = DockerSandbox(cfg, run.dir, standby, login)
    standby.wait(run.event)
    with sandbox.running():
        scout = make_scout(cfg)
        # Only a plan has usage windows to watch, so an API key must not count as one.
        has_plan = "CLAUDE_CODE_OAUTH_TOKEN" in login
        agent = ClaudeCode(
            sandbox,
            internet=cfg.internet == "open",
            plan=has_plan,
            writer=cfg.roles["writer"],
        )
        engine = Engine(cfg, run, Repo(run.dir), sandbox, agent, scout, standby)
        if cfg.roles["scout"].provider != "none":
            sandbox.on_question = partial(answer_question, engine)
        yield engine


def with_engine(folder: Path, action: str) -> bool:
    """Open a run, do one thing with it, and record why if it had to stop."""
    run = Run.load(folder)
    login = secrets()
    if not login:
        raise SystemExit(f"no Claude sign-in found; see README.md, or run: {sys.argv[0]} doctor")
    try:
        with opened(run, login) as engine:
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
