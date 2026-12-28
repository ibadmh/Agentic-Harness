"""The command line: plan, approve, work, status, deliver."""

from __future__ import annotations

import argparse
import json
import os
import re
import select
import signal
import subprocess
import sys
import termios
import time
import urllib.request
from collections import Counter
from importlib import resources
from pathlib import Path
from types import FrameType

from . import __version__, children, dashboard, usage
from .config import ConfigError
from .repo import GitError, Repo, git
from .report import report_text
from .runner import find, home, lock, runs, secrets, settings, with_engine
from .state import NEEDS_HUMAN, QUEUED, Run, RunState

STARTER = """\
# agentic-harness settings for this project. See default.toml in the harness for every option.

[gate]
setup = ["uv venv --allow-existing /deps/venv", "uv pip install -r requirements.txt"]
setup_inputs = ["requirements.txt"]

[[gate.checks]]
name = "tests"
run = "pytest -q"

[[gate.acceptance]]
pattern = "*test_*.py"
run = "pytest -q {files}"
"""


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.repo) / "harness.toml"
    if path.exists():
        raise SystemExit(f"{path} already exists")
    path.write_text(STARTER)
    print(f"wrote {path}; edit it to match the project's own commands")
    return 0


def cmd_build_image(args: argparse.Namespace) -> int:
    cfg = settings(Path(args.config) if args.config else None)
    text = resources.files(__package__).joinpath("docker/Dockerfile").read_text()
    return subprocess.run(["docker", "build", "-t", cfg.image, "-"], input=text.encode()).returncode


def read_hidden(prompt: str) -> str:
    """Read pasted text without showing it, even if the terminal split it over several lines."""
    print(prompt, end="", flush=True)
    fd = sys.stdin.fileno()
    before = termios.tcgetattr(fd)
    quiet = termios.tcgetattr(fd)
    quiet[3] &= ~(termios.ECHO | termios.ICANON)
    text = b""
    try:
        termios.tcsetattr(fd, termios.TCSADRAIN, quiet)
        while chunk := os.read(fd, 4096):
            text += chunk
            # A paste arrives at once, so a pause after an Enter means that it is complete.
            if text.strip() and text.endswith(b"\n") and not select.select([fd], [], [], 0.5)[0]:
                break
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, before)
        print()
    return "".join(text.decode(errors="replace").split())


def rejected(image: str, secret: dict[str, str]) -> str:
    """Ask Claude for one word. Returns why that failed, or nothing."""
    names = [x for key in secret for x in ("-e", key)]
    ask = ["claude", "-p", "Reply with OK", "--model", "claude-haiku-5-5", "--max-turns", "1"]
    try:
        p = subprocess.run(
            ["docker", "run", "--rm", *names, image, "timeout", "60", *ask],
            env={**os.environ, **secret}, capture_output=True, text=True, stdin=subprocess.DEVNULL,
        )  # fmt: skip
    except FileNotFoundError:
        return "docker is not installed"
    return "" if p.returncode == 0 else (p.stdout + p.stderr).strip()[-300:] or "no answer"


def cmd_sign_in(args: argparse.Namespace) -> int:
    """Get a token for a Claude plan and keep it where only this user can read it."""
    image = settings(None).image
    subprocess.run(["docker", "run", "--rm", "-it", image, "claude", "setup-token"], check=True)
    while True:
        token = read_hidden("Paste the token here, then press Enter (it stays hidden): ")
        problem = "it should start with sk-ant-oat"
        if token.startswith("sk-ant-oat"):
            print(f"Got {len(token)} characters. Checking with Claude...")
            problem = rejected(image, {"CLAUDE_CODE_OAUTH_TOKEN": token})
        if not problem:
            break
        print(f"That did not work: {problem}\nCopy the whole token and try again, or Ctrl+C.")
    home().mkdir(parents=True, exist_ok=True)
    path = home() / "credentials"
    path.unlink(missing_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(f"CLAUDE_CODE_OAUTH_TOKEN={token}\n")
    print(f"It works. Saved in {path}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = settings(Path(args.config) if args.config else None)
    ok = True

    def report(name: str, good: bool, fix: str, required: bool = True) -> None:
        nonlocal ok
        ok = ok and (good or not required)
        mark = "ok  " if good else ("FAIL" if required else "warn")
        print(f"{mark} {name}" + ("" if good else f": {fix}"))

    def works(*cmd: str) -> bool:
        try:
            return subprocess.run(cmd, capture_output=True).returncode == 0
        except FileNotFoundError:
            return False

    report("git", works("git", "--version"), "install git")
    report("docker", works("docker", "info"), "start Docker, and add yourself to its group")
    built = works("docker", "image", "inspect", cfg.image)
    report("sandbox image", built, "agentic-harness build-image")
    secret = secrets()
    problem = rejected(cfg.image, secret) if secret and built else "there is none"
    report("Claude sign-in", not problem, f"agentic-harness sign-in ({problem})")
    try:
        with urllib.request.urlopen(cfg.ollama_url + "/api/tags", timeout=5) as r:
            models = [m["name"] for m in json.load(r)["models"]]
        report("scout model", cfg.roles["scout"].model in models, "ollama pull it", False)
    except OSError:
        report("Ollama", False, f"not reachable at {cfg.ollama_url}; runs work without it", False)
    return 0 if ok else 1


def cmd_plan(args: argparse.Namespace) -> int:
    source = Path(args.repo).resolve()
    config = Path(args.config) if args.config else source / "harness.toml"
    if not config.is_file():
        raise SystemExit(f"{config} not found; create one with: agentic-harness init {source}")
    config_text = config.read_text(encoding="utf-8")
    cfg = settings(config)
    if not cfg.acceptance:
        raise SystemExit("harness.toml needs at least one [[gate.acceptance]] rule")
    design = "\n\n".join(Path(p).read_text(encoding="utf-8") for p in args.design)
    base = git("rev-parse", "--verify", f"{args.base}^{{commit}}", cwd=source).strip()
    if git("status", "--porcelain", cwd=source).strip():
        print(f"note: uncommitted changes in {source} are not part of this run", file=sys.stderr)
    name = re.sub(r"[^a-z0-9]+", "-", (args.name or source.name).lower()).strip("-")[:30]
    ident = f"{time.strftime('%Y%m%d-%H%M%S')}-{name}"
    held = lock()
    folder = home() / "runs" / ident
    state = RunState(id=ident, source=str(source), base=base, branch=f"harness/{ident}")
    Run.create(folder, state, design, config_text)
    Repo.copy(source, folder, base, state.branch)
    done = with_engine(folder, "plan")
    del held
    if not done:
        return 1
    print(f"\nPlan: {folder / 'plan.md'}\nStart it with: agentic-harness approve {ident}")
    if args.yes:
        approve(folder)
    return 0


def approve(folder: Path) -> None:
    run = Run.load(folder)
    if run.state.status not in {"planned", "paused", "finished"} or not run.state.tasks:
        raise SystemExit(f"{folder.name} is {run.state.status}; there is nothing to approve")
    for t in run.state.tasks:
        if t.status == NEEDS_HUMAN:  # approving again gives stuck tasks another chance
            t.status, t.attempts, t.note = QUEUED, 0, ""
            run.state.reviewed = False
    if run.state.open_findings:  # and gives the reviewer's findings another round
        run.state.open_findings, run.state.review_round, run.state.reviewed = [], 0, False
    run.state.status = "approved"
    run.save()
    print(f"approved {folder.name}; `agentic-harness work` will run it")


def cmd_approve(args: argparse.Namespace) -> int:
    approve(find(args.run))
    return 0


def cmd_work(args: argparse.Namespace) -> int:
    """Finish approved runs, oldest first. As a service, this is what survives a restart."""

    def stop(_signal: int, _frame: FrameType | None) -> None:
        raise SystemExit(143)  # unwinds normally, so containers are cleaned up

    signal.signal(signal.SIGTERM, stop)
    held = lock()
    while True:
        ready = [p for p in runs() if Run.load(p).state.status == "approved"]
        if ready:
            if with_engine(ready[0], "execute"):
                try:
                    deliver(ready[0])
                except GitError as e:
                    print(f"could not deliver {ready[0].name}: {e}", file=sys.stderr)
        elif args.forever:
            time.sleep(10)
        else:
            break
    del held
    return 0


def deliver(folder: Path) -> None:
    run = Run.load(folder)
    (folder / "report.md").write_text(report_text(run), encoding="utf-8")
    Repo(folder).deliver(Path(run.state.source), run.state.branch)
    print(f"branch {run.state.branch} is in {run.state.source}; nothing was merged or pushed")
    print(f"report: {folder / 'report.md'}")


def cmd_deliver(args: argparse.Namespace) -> int:
    deliver(find(args.run))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    if args.run is None:
        for path in runs():
            s = Run.load(path).state
            counts = Counter(t.status for t in s.tasks)
            if s.open_findings:
                counts["blocking problems from the review"] = len(s.open_findings)
            detail = ", ".join(f"{n} {k}" for k, n in counts.items())
            print(f"{s.id}  {s.status}  {detail or 'no plan yet'}  ${s.spend_usd:.2f}")
        return 0
    print(report_text(Run.load(find(args.run))))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentic-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, metavar="command")

    p = sub.add_parser("init", help="write a starter harness.toml into a repo")
    p.add_argument("repo")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("build-image", help="build the sandbox image")
    p.add_argument("--config")
    p.set_defaults(func=cmd_build_image)
    p = sub.add_parser("sign-in", help="sign in with a Claude plan")
    p.set_defaults(func=cmd_sign_in)
    p = sub.add_parser("doctor", help="check that everything a run needs is there")
    p.add_argument("--config")
    p.set_defaults(func=cmd_doctor)
    p = sub.add_parser("plan", help="turn a design into tasks")
    p.add_argument("repo")
    p.add_argument("--design", action="append", required=True, help="a text file; repeatable")
    p.add_argument("--config", help="defaults to harness.toml in the repo")
    p.add_argument("--base", default="HEAD", help="branch or commit to start from")
    p.add_argument("--name")
    p.add_argument("--yes", action="store_true", help="approve the plan without reading it")
    p.set_defaults(func=cmd_plan)
    p = sub.add_parser("approve", help="allow a plan to run, or resume a paused run")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_approve)
    p = sub.add_parser("work", help="run everything that is approved")
    p.add_argument("--forever", action="store_true", help="keep waiting for more (for a service)")
    p.set_defaults(func=cmd_work)
    p = sub.add_parser("status", help="list runs, or show one in detail")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("deliver", help="copy the branch so far into the source repo")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_deliver)

    p = sub.add_parser("dashboard", help="watch runs live in a browser, on this machine only")
    p.add_argument("--port", type=int, default=8765)
    p.set_defaults(func=lambda a: dashboard.serve(home(), a.port))
    p = sub.add_parser("scout", help="show how much the local model was used")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=lambda a: usage.show(find(a.run)))
    p = sub.add_parser("child", help="used by the harness itself: build one task of a parent run")
    p.add_argument("folder")
    p.set_defaults(func=lambda a: children.main(Path(a.folder)))

    args = parser.parse_args(argv)
    try:
        code: int = args.func(args)
        return code
    except (ConfigError, GitError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
