"""The command line: build, resume, status, deliver."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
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
from collections.abc import Iterator
from http.client import HTTPException
from importlib import resources
from pathlib import Path
from types import FrameType
from urllib.error import HTTPError

from . import __version__
from .claude import ClaudeCode, template
from .config import Config, ConfigError, parse
from .engine import Engine, Paused
from .meter import Meter
from .network import SECRETS, SandboxError
from .repo import GitError, Repo, git
from .report import notes, report_text
from .sandbox import DockerSandbox
from .standby import Standby
from .state import Run, RunState, write_atomic

STARTER = """\
# agentic-harness settings for this project. See default.toml in the harness for every option.

[gate]
# Installs what the project needs. It runs for the session, and again before the checks.
setup = ["uv venv --allow-existing /deps/venv", "uv pip install -r requirements.txt"]

# What has to pass at the end: on a fresh copy, after that install, with no network.
[[gate.checks]]
name = "tests"
run = "pytest -q"
"""


# -- settings and secrets on this machine --------------------------------------------------------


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


def login() -> dict[str, str]:
    found = secrets()
    if not found:
        raise SystemExit("no Claude sign-in found; run: agentic-harness sign-in")
    if "ANTHROPIC_API_KEY" in found:
        print("note: using ANTHROPIC_API_KEY, so every session is billed per token, not to a plan")
    return found


# -- runs ----------------------------------------------------------------------------------------


def runs() -> list[Path]:
    folder = home() / "builds"  # the runs of 0.1 to 0.3 are in runs/, and look different
    return sorted(p.parent for p in folder.glob("*/run.json")) if folder.is_dir() else []


def find(name: str | None) -> Path:
    if name is None and runs():
        return runs()[-1]
    for path in runs():
        if path.name == name:
            return path
    raise SystemExit(f"no such run: {name}" if name else "there are no runs yet")


@contextlib.contextmanager
def only_one() -> Iterator[None]:
    """One harness process works at a time: a run may use most of this machine's memory."""
    home().mkdir(parents=True, exist_ok=True, mode=0o700)
    with (home() / "lock").open("w") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another harness process is already working") from None
        yield


def work(folder: Path) -> bool:
    """Take a run to its end, or to where it needs a person, and deliver what there is."""

    def stop(_signal: int, _frame: FrameType | None) -> None:
        raise SystemExit(143)  # unwinds normally, so containers are cleaned up

    signal.signal(signal.SIGTERM, stop)
    secret = login()
    run, cfg = Run.load(folder), settings(folder / "config.toml")
    repo, sandbox = Repo(folder), DockerSandbox(cfg, folder, secret)
    try:
        with sandbox.running():
            Engine(
                cfg, run, repo, sandbox, ClaudeCode(cfg, sandbox), Meter(folder / "sessions"),
                Standby(cfg.standby_file),
            ).execute()  # fmt: skip
    except (Paused, SandboxError, GitError) as e:
        run.state.status, run.state.note = "paused", str(e)[:4000]
        run.save()
        run.event("paused", why=str(e)[:400])
    s = run.state
    if s.status != "paused":
        deliver(folder)
    else:
        print(f"Go on with: agentic-harness resume {s.id}")
    alert(f"{s.id}: {s.status}, ${sum(s.spend.values()):.2f}. {s.note}"[:1500])
    return s.status == "finished"


def deliver(folder: Path) -> None:
    run = Run.load(folder)
    path = folder / "report.md"
    path.write_text(report_text(run, settings(folder / "config.toml")), encoding="utf-8")
    print(f"report: {path}")
    try:
        Repo(folder).deliver(Path(run.state.source), run.state.branch)
    except GitError as e:  # for example because that very branch is checked out there
        print(f"the branch could not be updated: {e}", file=sys.stderr)
        return
    print(f"branch {run.state.branch} is in {run.state.source}; nothing was merged or pushed")


def cmd_build(args: argparse.Namespace) -> int:
    source = Path(args.repo).resolve()
    config = Path(args.config) if args.config else source / "harness.toml"
    if not config.is_file():
        raise SystemExit(f"{config} not found; create one with: agentic-harness init {source}")
    cfg = settings(config)
    if not cfg.checks:
        raise SystemExit(f"{config} needs at least one [[gate.checks]]: nothing else decides "
                         "when the work is done")  # fmt: skip
    brief = {Path(p).name: Path(p).read_text(encoding="utf-8") for p in args.brief}
    if len(brief) < len(args.brief):
        raise SystemExit("two files of the brief have the same name")
    login()
    base = git("rev-parse", "--verify", f"{args.base}^{{commit}}", cwd=source).strip()
    if git("status", "--porcelain", cwd=source).strip():
        print(f"note: uncommitted changes in {source} are not part of this run", file=sys.stderr)
    name = re.sub(r"[^a-z0-9]+", "-", (args.name or source.name).lower()).strip("-")[:30]
    ident = f"{time.strftime('%Y%m%d-%H%M%S')}-{name}"
    with only_one():
        folder = home() / "builds" / ident
        state = RunState(ident, str(source), base, f"harness/{ident}", budget_usd=args.budget or 0)
        Run.create(folder, state, brief, config.read_text(encoding="utf-8"))
        Repo.copy(source, folder, base, state.branch)
        print(f"{ident}: follow it with `agentic-harness status`, stop it with Ctrl+C, and go on "
              "with `agentic-harness resume`")  # fmt: skip
        return 0 if work(folder) else 1


def cmd_resume(args: argparse.Namespace) -> int:
    with only_one():
        if args.run is None:
            waiting = [p for p in runs() if Run.load(p).state.status == "running"]
            if not waiting:
                print("no run was cut off; name one to go on with a paused or finished run")
            return 0 if all([work(p) for p in waiting]) else 1
        run = Run.load(find(args.run))
        s = run.state
        if args.budget is not None:
            s.budget_usd = args.budget
        if args.say:
            s.todo, s.stage, s.repairs = template("say", text=args.say), "build", 0
        elif s.status == "failed":  # someone may have changed the settings, or just wants more
            s.stage, s.repairs = "check", 0
        elif s.status == "finished":
            raise SystemExit(f'{s.id} is finished; say what to change with: --say "..."')
        s.status, s.note = "running", ""
        run.save()
        return 0 if work(run.dir) else 1


def cmd_status(args: argparse.Namespace) -> int:
    if args.run is None and args.all:
        for path in runs():
            s = Run.load(path).state
            print(f"{s.id}  {s.status}  {s.stage}  ${sum(s.spend.values()):.2f}  {s.note[:80]}")
        return 0
    run = Run.load(find(args.run))
    print(report_text(run, settings(run.dir / "config.toml")))
    if run.state.status in {"running", "paused"}:
        print(f"Now: {run.state.stage}")
        spent = Meter(run.dir / "sessions").spend()
        print(f"Spent up to this moment: ${sum(spent.values()):.2f}\n")
        print(notes(run) or "The lead has written no notes yet.")
    return 0


def cmd_deliver(args: argparse.Namespace) -> int:
    deliver(find(args.run))
    return 0


# -- setting up ----------------------------------------------------------------------------------


def cmd_init(args: argparse.Namespace) -> int:
    path = Path(args.repo) / "harness.toml"
    try:
        with path.open("x", encoding="utf-8") as f:
            f.write(STARTER)
    except FileExistsError:
        raise SystemExit(f"{path} already exists, so it was left as it is") from None
    print(f"wrote {path}; edit it to match your project")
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
    print(f"It works. Saved in {save_credential('CLAUDE_CODE_OAUTH_TOKEN', token)}")
    return 0


def post(url: str, text: str) -> str:
    """Post one message to a Discord webhook. Returns why that failed, or nothing."""
    request = urllib.request.Request(
        url,
        json.dumps({"content": text, "allowed_mentions": {"parse": []}}).encode(),
        # Discord turns away Python's own name.
        {"Content-Type": "application/json", "User-Agent": f"agentic-harness/{__version__}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as r:
            status: int = r.status
    except HTTPError as e:
        return f"HTTP {e.code}"
    except (OSError, HTTPException) as e:
        return type(e).__name__  # the message itself could repeat the address
    # Discord answers a message with 204. A redirect would end in some other page's 200.
    return "" if status == 204 else f"HTTP {status}"


def alert(text: str) -> None:
    """Tell the person that a run ended. Whoever has the address can post, so never print it."""
    url = os.environ.get("DISCORD_WEBHOOK_URL") or stored().get("DISCORD_WEBHOOK_URL", "")
    if url and (problem := post(url, text)):
        print(f"the alert was not sent ({problem})", file=sys.stderr)


def cmd_set_webhook(args: argparse.Namespace) -> int:
    """Keep the Discord address that alerts go to. It works like a password, so it is hidden."""
    url = read_hidden("Paste the Discord webhook URL, then press Enter (it stays hidden): ")
    if not re.fullmatch(r"https://(discord|discordapp)\.com/api/webhooks/[A-Za-z0-9/?=&._-]+", url):
        raise SystemExit("that is not https://discord.com/api/webhooks/...; nothing was saved")
    if problem := post(url, "agentic-harness can send alerts here."):
        raise SystemExit(f"Discord did not accept a test message ({problem}); nothing was saved")
    print(f"Sent a test message. Saved in {save_credential('DISCORD_WEBHOOK_URL', url)}")
    return 0


def cmd_doctor(args: argparse.Namespace) -> int:
    cfg = settings(Path(args.config) if args.config else None)
    ok = True

    def report(name: str, good: bool, fix: str) -> None:
        nonlocal ok
        ok = ok and good
        print(f"{'ok  ' if good else 'FAIL'} {name}" + ("" if good else f": {fix}"))

    def says(*cmd: str) -> str:
        try:
            p = subprocess.run(cmd, capture_output=True, text=True)
        except FileNotFoundError:
            return ""
        return p.stdout if p.returncode == 0 else ""

    report("git", bool(says("git", "--version")), "install git")
    server = says("docker", "version", "--format", "{{.Server.Version}}")
    report("docker", bool(server), "start Docker, and add yourself to its group")
    new_enough = int((re.match(r"\d+", server) or ["0"])[0]) >= 28
    report("Docker 28 or newer", new_enough, "update it; older ones cannot close off the host")
    built = bool(says("docker", "image", "inspect", cfg.image))
    report("sandbox image", built, "agentic-harness build-image")
    secret = secrets()
    problem = rejected(cfg.image, secret) if secret and built else "there is none"
    report("Claude sign-in", not problem, f"agentic-harness sign-in ({problem})")
    return 0 if ok else 1


def dollars(text: str) -> float:
    value = float(text)
    if not 0 < value < float("inf"):
        raise ValueError
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="agentic-harness", description=__doc__)
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(required=True, metavar="command")

    p = sub.add_parser("init", help="write a starter harness.toml into a repo")
    p.add_argument("repo")
    p.set_defaults(func=cmd_init)
    p = sub.add_parser("build", help="build what a brief describes, on a new branch")
    p.add_argument("repo")
    p.add_argument("brief", nargs="+", help="text files that say what to build")
    p.add_argument("--config", help="defaults to harness.toml in the repo")
    p.add_argument("--base", default="HEAD", help="branch or commit to start from")
    p.add_argument("--name")
    p.add_argument("--budget", type=dollars, metavar="USD", help="pause at this estimated cost")
    p.set_defaults(func=cmd_build)
    p = sub.add_parser("resume", help="go on with a run; without a name, with all cut-off ones")
    p.add_argument("run", nargs="?")
    p.add_argument("--budget", type=dollars, metavar="USD", help="the new cap, in total")
    p.add_argument("--say", metavar="TEXT", help="what the lead has to change")
    p.set_defaults(func=cmd_resume)
    p = sub.add_parser("status", help="show the latest run, or the one you name")
    p.add_argument("run", nargs="?")
    p.add_argument("--all", action="store_true", help="one line for every run")
    p.set_defaults(func=cmd_status)
    p = sub.add_parser("deliver", help="put the branch so far into the source repo")
    p.add_argument("run", nargs="?")
    p.set_defaults(func=cmd_deliver)
    p = sub.add_parser("build-image", help="build the sandbox image")
    p.add_argument("--config")
    p.set_defaults(func=cmd_build_image)
    p = sub.add_parser("sign-in", help="sign in with a Claude plan")
    p.set_defaults(func=cmd_sign_in)
    p = sub.add_parser("set-webhook", help="have a Discord channel told when a run ends")
    p.set_defaults(func=cmd_set_webhook)
    p = sub.add_parser("doctor", help="check that everything a run needs is there")
    p.add_argument("--config")
    p.set_defaults(func=cmd_doctor)

    args = parser.parse_args(argv)
    try:
        code: int = args.func(args)
        return code
    except (ConfigError, GitError, SandboxError, OSError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
