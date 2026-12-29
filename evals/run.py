"""Compare ways of building the same design: this harness, the released 0.1, plain Claude Code.

    python evals/run.py prepare notes /tmp/fresh
    python evals/run.py build notes --with v0.3 --out ~/evals/notes-1
    python evals/run.py score ~/evals/notes-1
    python evals/run.py compare ~/evals/notes-*

`score` also takes any other git repo or folder. See README.md beside this file.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src"))

from agentic_harness import deps  # noqa: E402
from agentic_harness.config import parse  # noqa: E402
from agentic_harness.context import template  # noqa: E402
from agentic_harness.network import SECRETS, docker  # noqa: E402
from agentic_harness.repo import GitError, Repo, git  # noqa: E402
from agentic_harness.runner import home, opened, secrets  # noqa: E402
from agentic_harness.sandbox import tail  # noqa: E402
from agentic_harness.sessions import STR, Paused, ask, object_schema  # noqa: E402
from agentic_harness.state import Run, RunState, write_atomic  # noqa: E402

from scoring import comparison, machine_settings, read_result, score, session_logs, windows  # noqa: E402

RELEASED = {"v0.1": "f77a482", "v0.2": "3fa9d89"}  # v0.3 is this checkout
WAYS = ("v0.3", "v0.2", "v0.1", "claude", "lead")
SINGLE = {"claude", "lead"}  # one session for all of it; `lead` has a small model do the typing
TASK_LINES = 3000  # what one session is known to build well: all of `notes`, with its tests
NAMES = sorted(p.parent.name for p in HERE.glob("*/design.md"))
PROMPT = """\
Build everything that design.md in this folder describes, completely, and test it.

- Follow AGENTS.md. Write automated tests for every row of the test case table.
- The commands under gate.checks in harness.toml must pass. They will run without a network.
- Nobody can answer questions or help. Do not stop before all of it is built and you have checked
  it yourself against every part of the design.
- There is no git here. Your files are committed for you when you are done.

Then answer with a short summary of what works and what does not."""


# -- prepare -------------------------------------------------------------------------------------


def prepare(name: str, folder: Path, more: str = "") -> None:
    """A fresh repo with the design and a start, and nothing else of this folder."""
    folder = folder.expanduser().resolve()
    if folder == REPO or REPO in folder.parents:
        raise SystemExit("choose a folder outside this repo, where no builder can find the tests")
    if folder.exists() and any(folder.iterdir()):
        raise SystemExit(f"{folder} is not empty")
    shutil.copytree(HERE / name / "start", folder, dirs_exist_ok=True)
    shutil.copy(HERE / name / "design.md", folder)
    (folder / "tests").mkdir(exist_ok=True)
    (folder / "tests" / ".gitkeep").touch()
    with (folder / "harness.toml").open("a", encoding="utf-8") as f:
        f.write(more)
    git("init", "-q", "-b", "main", cwd=folder)
    git("add", "-A", cwd=folder)
    git("commit", "-q", "-m", "Start with the design", cwd=folder)


def settings_for(name: str, way: str, args: argparse.Namespace) -> str:
    """What harness.toml gets besides the commands, which are the same for every way."""
    lines = ["", "[sandbox]", f"image = {json.dumps(args.image)}", ""]
    lines += ["[limits]", f"run_budget_usd = {args.cap}"]
    if way != "v0.1":  # which refuses settings it does not know
        # This script does the stopping, so that every way is stopped at the same point.
        lines += [f"workers = {args.workers}", "pause_at_usage = 1.0"]
    if way == "v0.3":
        lines += [f"task_lines = {TASK_LINES}", "resume_below = 150000"]
        lines += ["", "[roles.tester]", 'provider = "none"']
    if way in {"v0.3", *SINGLE}:
        lines += ["", "[roles.builder]", f"model = {json.dumps(args.model)}"]
        lines += [f"effort = {json.dumps(parse('').roles['escalation'].effort)}"]
    if way == "v0.3":
        lines += ["max_turns = 200", "timeout_minutes = 90", "max_budget_usd = 15.0"]
    if way in SINGLE:
        lines += ["max_turns = 5000", "timeout_minutes = 1440", f"max_budget_usd = {args.cap}"]
        lines += ["", "[roles.scout]", 'provider = "none"']
    if way in {"v0.3", "lead"}:
        lines += ["", "[roles.writer]", 'provider = "claude"']
    app = HERE / name / "app.toml"
    starts_it = way in {"v0.3", "v0.2"} and app.is_file()
    return "\n".join(lines) + "\n" + (app.read_text(encoding="utf-8") if starts_it else "")


# -- build ---------------------------------------------------------------------------------------


def harness_command(way: str, out: Path) -> list[str]:
    if way not in RELEASED:
        return [sys.executable, "-m", "agentic_harness"]
    copy = out / f"harness-{way}"
    packed = subprocess.run(
        ["git", "archive", RELEASED[way]], cwd=REPO, capture_output=True, check=True
    )
    with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as tar:
        tar.extractall(copy, filter="data")
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH"}}
    subprocess.run(["uv", "sync", "-q", "--frozen", "--no-dev"], cwd=copy, env=env, check=True)
    return [str(copy / ".venv" / "bin" / "agentic-harness")]


def used_now(runs: Path) -> float:
    """The share of the 5-hour window that the latest session has heard of."""
    logs = [log for run in runs.glob("*") for log in session_logs(run)]
    for log in sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True)[:10]:
        if seen := [used for ends, used in windows(tail(log).split("\n")) if ends > time.time()]:
            return seen[-1]
    return 0.0


def watched(command: list[str], env: dict[str, str], out: Path, stop_at: float) -> str:
    """Run a harness command until it ends or the window is used. Returns why it was stopped."""
    with (out / "build.log").open("ab") as log:
        p = subprocess.Popen(
            command, env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
            start_new_session=True,
            # Started from a script, this could be ignored, and then nothing would clean up.
            preexec_fn=lambda: signal.signal(signal.SIGINT, signal.SIG_DFL),
        )  # fmt: skip
        why = ""
        try:
            while p.poll() is None:
                if (used := used_now(out / "home" / "runs")) >= stop_at:
                    why = f"{used:.0%} of the 5-hour window is used"
                    break
                with contextlib.suppress(subprocess.TimeoutExpired):
                    p.wait(2)
        finally:
            if p.poll() is None:
                p.send_signal(signal.SIGINT)  # both versions then remove their containers
                try:
                    p.wait(90)
                except subprocess.TimeoutExpired:
                    os.killpg(p.pid, signal.SIGKILL)
                    sweep(out / "home" / "runs")
    return why


def sweep(runs: Path) -> None:
    """Remove what a harness that had to be killed left behind."""
    for run in runs.glob("*"):
        mine = f"name=^swe-{re.escape(run.name)}[.-]"
        for kind, remove in (
            (["ps", "-aq"], ["rm", "-f"]),
            (["network", "ls", "-q"], ["network", "rm"]),
        ):
            if ids := docker(*kind, "--filter", mine, check=False).split():
                docker(*remove, *ids, check=False)


def with_harness(way: str, out: Path, args: argparse.Namespace, login: dict[str, str]) -> str:
    env = {k: v for k, v in os.environ.items() if k not in {*SECRETS, "VIRTUAL_ENV", "PYTHONPATH"}}
    env |= {"AGENTIC_HARNESS_HOME": str(out / "home"), **login}
    command, repo = harness_command(way, out), out / "repo"
    if way not in RELEASED:
        env["PYTHONPATH"] = str(REPO / "src")
    # Containers are named after the run, and two builds may start in the same second.
    name = f"{args.name}-{os.getpid()}"
    plan = ["plan", str(repo), "--design", str(repo / "design.md"), "--yes", "--name", name]
    for step in (plan, ["work"]):
        if why := watched([*command, *step], env, out, args.stop_at):
            break
    run = next(iter((out / "home" / "runs").glob("*/run.json")), None)
    if run is None:
        raise SystemExit(f"the harness made no run; see {out / 'build.log'}")
    state = json.loads(run.read_text(encoding="utf-8"))
    if state["status"] != "finished":  # a finished run has delivered its branch by itself
        subprocess.run([*command, "deliver"], env=env, capture_output=True)
    return why or (
        "finished" if state["status"] == "finished" else state["note"] or "did not start"
    )


def with_claude(out: Path, args: argparse.Namespace, login: dict[str, str]) -> str:
    """One session, asked by the harness's own code, so container, network and tools are equal."""
    repo = out / "repo"
    ident = f"{time.strftime('%Y%m%d-%H%M%S')}-{args.way}-{args.name}-{os.getpid()}"
    base = git("rev-parse", "HEAD", cwd=repo).strip()
    state = RunState(id=ident, source=str(repo), base=base, branch=f"claude/{ident}")
    folder = out / "home" / "runs" / ident
    config = (repo / "harness.toml").read_text(encoding="utf-8")
    run = Run.create(folder, state, (repo / "design.md").read_text(encoding="utf-8"), config)
    copy = Repo.copy(repo, folder, base, state.branch)
    why, ended = "", threading.Event()
    prompt = f"{PROMPT}\n\n{template('lead')}" if args.way == "lead" else PROMPT
    with opened(run, login) as engine:

        def watch() -> None:
            nonlocal why
            while not ended.wait(2):
                if (used := used_now(folder.parent)) >= args.stop_at:
                    why = f"{used:.0%} of the 5-hour window is used"
                    engine.sandbox.cleanup()  # type: ignore[attr-defined]
                    return

        def sleep(seconds: float) -> None:
            if why:  # the session looks like an outage then, and must not start again
                raise Paused(why)
            time.sleep(seconds)

        engine.sleep = sleep
        if problem := deps.install(engine.cfg, run, engine.repo, engine.sandbox):
            raise SystemExit(problem)
        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        try:
            answer = ask(engine, "builder", prompt, object_schema(summary=STR), args.way)
            state.note = answer.problem or answer.data["summary"]  # type: ignore[index]
            why = why or answer.problem or "finished"
        except Paused as e:
            state.note = why = str(e)
        finally:
            ended.set()
            watcher.join()
            state.status = "finished" if why == "finished" else "paused"
            run.save()
            copy.stage()
            copy.commit("What the session built")
            copy.deliver(repo, state.branch)
    return why


def build(args: argparse.Namespace) -> None:
    out = args.out = args.out.expanduser().resolve()
    way = args.way
    login = secrets()
    if not login:
        raise SystemExit("no Claude sign-in found; run: agentic-harness sign-in")
    prepare(args.name, out / "repo", settings_for(args.name, way, args))
    machine = machine_settings(home())
    (out / "home").mkdir(mode=0o700)
    (out / "home" / "config.toml").write_text(machine, encoding="utf-8")
    os.environ["AGENTIC_HARNESS_HOME"] = str(out / "home")  # nothing is mixed with other runs
    facts = {
        "name": args.name, "way": way, "workers": args.workers if way in {"v0.3", "v0.2"} else 1,
        "model": args.model if way in {"v0.3", *SINGLE} else "",
        "image": args.image, "cap_usd": args.cap,
        "stop_at": args.stop_at, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }  # fmt: skip
    with contextlib.suppress(GitError):
        facts["commit"] = RELEASED.get(way) or git("rev-parse", "HEAD", cwd=REPO).strip()
    begin, why = time.monotonic(), "interrupted"
    try:
        why = (
            with_claude(out, args, login) if way in SINGLE else with_harness(way, out, args, login)
        )
    finally:
        facts |= {"seconds": round(time.monotonic() - begin), "stopped": why}
        write_atomic(out / "build.json", json.dumps(facts, indent=2) + "\n")
    print(f"{why}\nnext: python evals/run.py score {out}")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawTextHelpFormatter
    )
    sub = parser.add_subparsers(required=True, metavar="command")
    image = parse("").image
    p = sub.add_parser("prepare", help="make the fresh repo that a builder starts from")
    p.add_argument("name", choices=NAMES)
    p.add_argument("folder", type=Path)
    p.set_defaults(run_it=lambda a: prepare(a.name, a.folder))
    p = sub.add_parser("build", help="build a design one way; this costs money or plan usage")
    p.add_argument("name", choices=NAMES)
    p.add_argument("--with", dest="way", choices=WAYS, required=True)
    p.add_argument("--out", type=Path, required=True, help="a new folder outside this repo")
    p.add_argument(
        "--workers", type=int, default=1, help="tasks at the same time, for v0.3 and v0.2"
    )
    p.add_argument(
        "--cap", type=float, default=25.0, help="stop at this estimated cost, in dollars"
    )
    p.add_argument("--stop-at", type=float, default=0.8, help="share of the 5-hour window")
    p.add_argument(
        "--model", default=parse("").roles["escalation"].model, help="for v0.3, claude and lead"
    )
    p.add_argument("--image", default=image, help="the container image, for every way")
    p.set_defaults(run_it=build)
    p = sub.add_parser("score", help="run the hidden tests on a copy of the result")
    p.add_argument("folder", type=Path, help="the --out of a build, or any git repo or folder")
    p.add_argument("--branch", default="", help="a branch or commit; the default is what was built")
    p.add_argument("--name", choices=NAMES, help="the design, when there is no build.json")
    p.add_argument("--way", help="what built it, as the name of a column in compare")
    p.add_argument("--run", type=Path, help="a harness run folder, or a JSON file from `claude -p`")
    p.add_argument("--out", type=Path, help="where result.json goes")
    p.add_argument("--image", default=image)
    p.set_defaults(run_it=score)
    p = sub.add_parser("compare", help="one table of several results")
    p.add_argument("folders", type=Path, nargs="+", help="folders with a result.json")
    p.set_defaults(run_it=lambda a: print(comparison([read_result(f) for f in a.folders])))
    args = parser.parse_args()
    args.run_it(args)


if __name__ == "__main__":
    main()
