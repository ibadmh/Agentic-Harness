"""Compare ways of building the same design: this harness, the released 0.1, plain Claude Code.

    python evals/run.py prepare notes /tmp/fresh
    python evals/run.py build notes --with v0.2 --out ~/evals/notes-1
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
import statistics
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(REPO / "src"))

from agentic_harness import deps  # noqa: E402
from agentic_harness.claude import measure, read_lines  # noqa: E402
from agentic_harness.config import parse  # noqa: E402
from agentic_harness.network import SECRETS, docker  # noqa: E402
from agentic_harness.repo import GitError, Repo, git  # noqa: E402
from agentic_harness.runner import home, opened, secrets  # noqa: E402
from agentic_harness.sandbox import DockerSandbox, Output, read_untrusted, tail  # noqa: E402
from agentic_harness.sessions import STR, Paused, ask, object_schema  # noqa: E402
from agentic_harness.standby import Standby  # noqa: E402
from agentic_harness.state import Run, RunState, write_atomic  # noqa: E402

RELEASED = "f77a482"
WAYS = ("v0.2", "v0.1", "claude")
NAMES = sorted(p.parent.name for p in HERE.glob("*/design.md"))
CODE = {".py", ".js", ".html", ".css", ".sh", ".sql"}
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
    if way == "claude":
        lines += ["", "[roles.builder]", f"model = {json.dumps(args.model)}"]
        lines += [f"effort = {json.dumps(parse('').roles['escalation'].effort)}"]
        lines += ["max_turns = 5000", "timeout_minutes = 1440", f"max_budget_usd = {args.cap}"]
        lines += ["", "[roles.scout]", 'provider = "none"']
    extra = HERE / name / f"{way}.toml"
    return "\n".join(lines) + "\n" + (extra.read_text(encoding="utf-8") if extra.is_file() else "")


# -- build ---------------------------------------------------------------------------------------


def machine_settings(source: Path) -> str:
    """Only the standby file and the container label: they protect this PC, whatever builds."""
    file = source / "config.toml"
    found = tomllib.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    text = ""
    for table, key in (("sandbox", "label"), ("standby", "file")):
        if value := found.get(table, {}).get(key):
            text += f"[{table}]\n{key} = {json.dumps(value)}\n"
    return text


def harness_command(way: str, out: Path) -> list[str]:
    if way == "v0.2":
        return [sys.executable, "-m", "agentic_harness"]
    copy = out / "harness-0.1"
    packed = subprocess.run(["git", "archive", RELEASED], cwd=REPO, capture_output=True, check=True)
    with tarfile.open(fileobj=io.BytesIO(packed.stdout)) as tar:
        tar.extractall(copy, filter="data")
    env = {k: v for k, v in os.environ.items() if k not in {"VIRTUAL_ENV", "PYTHONPATH"}}
    subprocess.run(["uv", "sync", "-q", "--frozen", "--no-dev"], cwd=copy, env=env, check=True)
    return [str(copy / ".venv" / "bin" / "agentic-harness")]


def session_logs(run: Path) -> list[Path]:
    """The transcripts of a run and of its children, the oldest first."""
    found = [*run.glob("logs/*.json"), *run.glob("children/*/logs/*.json")]
    return sorted(found, key=lambda p: p.stat().st_mtime)


def windows(lines: Iterable[str]) -> Iterator[tuple[float, float]]:
    """Every report of the 5-hour window: when it ends, and the share that is used."""
    for line in lines:
        if line.startswith("{") and '"rate_limit_event"' in line:
            with contextlib.suppress(ValueError, KeyError, TypeError, AttributeError):
                window = json.loads(line)["rate_limit_info"]["unifiedWindows"]["five_hour"]
                yield float(window["resetsAt"]), float(window["utilization"])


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
        for kind, remove in ((["ps", "-aq"], ["rm", "-f"]), (["network", "ls", "-q"], ["network", "rm"])):
            if ids := docker(*kind, "--filter", mine, check=False).split():
                docker(*remove, *ids, check=False)


def with_harness(way: str, out: Path, args: argparse.Namespace, login: dict[str, str]) -> str:
    env = {k: v for k, v in os.environ.items() if k not in {*SECRETS, "VIRTUAL_ENV", "PYTHONPATH"}}
    env |= {"AGENTIC_HARNESS_HOME": str(out / "home"), **login}
    command, repo = harness_command(way, out), out / "repo"
    if way == "v0.2":
        env["PYTHONPATH"] = str(REPO / "src")
    plan = ["plan", str(repo), "--design", str(repo / "design.md"), "--yes"]
    for step in (plan, ["work"]):
        if why := watched([*command, *step], env, out, args.stop_at):
            break
    run = next(iter((out / "home" / "runs").glob("*/run.json")), None)
    if run is None:
        raise SystemExit(f"the harness made no run; see {out / 'build.log'}")
    state = json.loads(run.read_text(encoding="utf-8"))
    if state["status"] != "finished":  # a finished run has delivered its branch by itself
        subprocess.run([*command, "deliver"], env=env, capture_output=True)
    return why or ("finished" if state["status"] == "finished" else state["note"] or "did not start")


def with_claude(out: Path, args: argparse.Namespace, login: dict[str, str]) -> str:
    """One session, asked by the harness's own code, so container, network and tools are equal."""
    repo = out / "repo"
    ident = f"{time.strftime('%Y%m%d-%H%M%S')}-claude-{args.name}"
    base = git("rev-parse", "HEAD", cwd=repo).strip()
    state = RunState(id=ident, source=str(repo), base=base, branch=f"claude/{ident}")
    folder = out / "home" / "runs" / ident
    config = (repo / "harness.toml").read_text(encoding="utf-8")
    run = Run.create(folder, state, (repo / "design.md").read_text(encoding="utf-8"), config)
    copy = Repo.copy(repo, folder, base, state.branch)
    why, ended = "", threading.Event()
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
            answer = ask(engine, "builder", PROMPT, object_schema(summary=STR), "claude")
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
        "name": args.name, "way": way, "workers": args.workers if way == "v0.2" else 1,
        "model": args.model if way == "claude" else "", "image": args.image, "cap_usd": args.cap,
        "stop_at": args.stop_at, "started": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }  # fmt: skip
    with contextlib.suppress(GitError):
        facts["commit"] = RELEASED if way == "v0.1" else git("rev-parse", "HEAD", cwd=REPO).strip()
    begin, why = time.monotonic(), "interrupted"
    try:
        why = with_claude(out, args, login) if way == "claude" else with_harness(way, out, args, login)
    finally:
        facts |= {"seconds": round(time.monotonic() - begin), "stopped": why}
        write_atomic(out / "build.json", json.dumps(facts, indent=2) + "\n")
    print(f"{why}\nnext: python evals/run.py score {out}")


# -- score ---------------------------------------------------------------------------------------


@contextlib.contextmanager
def grader(run: Path, image: str) -> Iterator[Callable[[str, Path], Output]]:
    """Runs a script on the copy, in a container without a network and without credentials."""
    config = f"{(run / 'config.toml').read_text(encoding='utf-8')}\n[sandbox]\nimage = {json.dumps(image)}\n"
    cfg = parse(config, machine_settings(home()))
    box = DockerSandbox(cfg, run, Standby(cfg.standby_file), {})
    with box.running():
        loaded = Run.load(run)
        if problem := deps.install(cfg, loaded, Repo(run), box):
            raise SystemExit(problem)
        yield box.check


def copy_of(code: Path, branch: str, name: str, folder: Path) -> Repo:
    """The code to score, in a run folder of its own. The original is only read."""
    if not (code / ".git").exists() and not (code / "HEAD").is_file():  # a plain folder
        plain = folder.with_name("plain")
        skip = shutil.ignore_patterns(".git", ".venv", "node_modules", "__pycache__")
        shutil.copytree(code, plain, symlinks=True, ignore=skip)
        git("init", "-q", "-b", "main", cwd=plain)
        git("add", "-A", "-f", cwd=plain)
        git("commit", "-q", "--allow-empty", "-m", "To score", cwd=plain)
        code, branch = plain, "main"
    base = git("rev-parse", "--verify", f"{branch or 'HEAD'}^{{commit}}", cwd=code).strip()
    config = (HERE / name / "start" / "harness.toml").read_text(encoding="utf-8")
    Run.create(folder, RunState(folder.name, str(code), base, "score"), "", config)
    return Repo.copy(code, folder, base, "score")


def hidden_tests(folder: str, project: str, python: str = "python") -> str:
    return (
        f"cd {folder} && PROJECT={project} PYTHONPATH={folder} timeout 900 {python} -B -m pytest -q"
        " -p checks -p no:cacheprovider -c /dev/null --rootdir=. --tb=short ."
    )


def read_checks(lines: Iterable[str]) -> list[dict]:
    """What the plugin in checks.py reported. A test that was begun but never ended has failed."""
    found: dict[str, dict] = {}
    for line in lines:
        if line.startswith("##check "):
            data = json.loads(line[8:])
            found.setdefault(data["name"], {"outcome": "failed", "why": "no result"}).update(data)
    return list(found.values())


def lines_of_code(repo: Repo) -> dict[str, int]:
    count = {"code": 0, "tests": 0}
    for name in repo.files():
        path = Path(name)
        if path.suffix in CODE:
            with contextlib.suppress(OSError):
                text = read_untrusted(repo.work / name, 5_000_000)
                test = path.parts[0] == "tests" or path.name.startswith("test_")
                count["tests" if test else "code"] += sum(bool(x.strip()) for x in text.split("\n"))
    return count


def used_by(path: Path) -> dict[str, object]:
    """Time, cost and tokens, from a harness run folder or from Claude Code's own JSON output."""
    if path.is_dir():
        logs = [read_lines(log) for log in session_logs(path)]
    else:
        text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(text)
            logs = [[json.dumps(x) for x in (data if isinstance(data, list) else [data])]]
        except ValueError:  # stream-json: one object per line
            logs = [text.split("\n")]
    answers = [measure(lines) for lines in logs]
    answers = [a for a in answers if a.turns or a.cost_usd or a.input_tokens]
    results = [json.loads(x) for lines in logs for x in lines if x.startswith("{") and '"result"' in x]
    results = [r for r in results if r.get("type") == "result"]
    ends: dict[int, list[float]] = {}
    for lines in logs:
        for end, used in windows(lines):
            ends.setdefault(round(end / 600), []).append(used)
    facts: dict[str, object] = {
        "cost_usd": round(sum(a.cost_usd for a in answers), 4),
        "tokens_in": sum(a.input_tokens for a in answers),
        "tokens_cached": sum(a.cache_tokens for a in answers),
        "tokens_out": sum(a.output_tokens for a in answers),
        "sessions": len(answers),
        "api_seconds": round(sum(r.get("duration_api_ms") or 0 for r in results) / 1000),
        "wall_seconds": round(sum(r.get("duration_ms") or 0 for r in results) / 1000),
        # Counts everything the account did meanwhile. A window that was reset counts again.
        "window_share": round(sum(max(u) - min(u) for u in ends.values()), 3) if ends else None,
    }
    if path.is_dir():
        state = json.loads((path / "run.json").read_text(encoding="utf-8"))
        tasks = state["tasks"]
        still = [f for f in state.get("findings", []) if f["status"] == "open"]
        # 0.1 does not count a session that was cut off, and may overwrite the log of one.
        facts["cost_usd"] = round(max(facts["cost_usd"], state["spend_usd"]), 4)  # type: ignore[type-var]
        if tasks:
            facts |= {
                "tasks": len(tasks), "attempts": sum(t["attempts"] for t in tasks),
                "given_up": sum(t["status"] == "needs_human" for t in tasks),
                "open_findings": max(len(still), len(state["open_findings"])),
            }  # fmt: skip
        events = (path / "events.jsonl").read_text(encoding="utf-8").splitlines()
        times = [datetime.fromisoformat(json.loads(line)["at"]) for line in events]
        if times:
            facts["wall_seconds"] = round((times[-1] - times[0]).total_seconds())
    return facts


def score(args: argparse.Namespace) -> dict:
    folder, facts = args.folder.expanduser().resolve(), {}
    if (folder / "build.json").is_file():
        facts = json.loads((folder / "build.json").read_text(encoding="utf-8"))
        run = next((folder / "home" / "runs").glob("*/run.json"))
        branch = args.branch or json.loads(run.read_text(encoding="utf-8"))["branch"]
        code, used, out = folder / "repo", args.run or run.parent, args.out or folder
    else:
        if not (args.name and args.way and args.out):
            raise SystemExit("without a build.json, give --name, --way and --out as well")
        code, branch, used, out = folder, args.branch, args.run, args.out.expanduser().resolve()
        if folder in (out, *out.parents):
            raise SystemExit("--out must be outside of what is scored")
    name = args.name or facts["name"]
    result = {**facts, "name": name, "way": args.way or facts["way"], "branch": branch or "HEAD"}
    if used:
        wall = facts.get("seconds")
        result |= used_by(used.expanduser())
        result["wall_seconds"] = wall or result["wall_seconds"]
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="evals-") as temporary:
        copy = Path(temporary) / f"score-{os.getpid()}"
        repo = copy_of(code, branch, name, copy)
        result["lines"] = lines_of_code(repo)
        cfg = parse((copy / "config.toml").read_text(encoding="utf-8"))
        with grader(copy, args.image) as run_script:
            own = {}
            for check in cfg.checks:
                got = run_script(check.run, copy / "logs" / f"own-{check.name}.log")
                none = "no tests ran" in got.text and got.code == 0
                own[check.name] = "none" if none else "passed" if got.code == 0 else "failed"
            repo.discard()  # what the project's own tests left behind
            # Only now do the hidden tests come near the code, and only near this copy.
            hidden = repo.work / f".hidden-{os.getpid()}"
            shutil.copytree(HERE / name / "hidden", hidden)
            shutil.copy(HERE / "checks.py", hidden)
            log = copy / "logs" / "hidden.log"
            run_script(f"cp -r {hidden.name} /tmp/h && {hidden_tests('/tmp/h', '/work')}", log)
            checks = read_checks(read_lines(log))
            shutil.copy(log, out / "hidden.log")
    if not checks:
        raise SystemExit(f"the hidden tests did not run; see {out / 'hidden.log'}")
    groups: dict[str, dict[str, int]] = {}
    for c in checks:
        group = groups.setdefault(c["group"], {"passed": 0, "failed": 0, "not run": 0})
        group[c["outcome"]] += 1
    total = {k: sum(g[k] for g in groups.values()) for k in ("passed", "failed", "not run")}
    result |= {"own_checks": own, "hidden": total, "groups": groups, "checks": checks}
    write_atomic(out / "result.json", json.dumps(result, indent=2, ensure_ascii=False) + "\n")
    print(f"{total['passed']} of {len(checks)} hidden checks passed, {total['failed']} failed, "
          f"{total['not run']} not run: {out / 'result.json'}")  # fmt: skip
    return result


# -- compare -------------------------------------------------------------------------------------


def share(part: dict[str, int]) -> float | None:
    ran = part["passed"] + part["failed"]
    return 100 * part["passed"] / ran if ran else None


ROWS: list[tuple[str, Callable[[dict], float | None]]] = [
    ("Hidden checks passed, %", lambda r: share(r["hidden"])),
    ("Hidden checks not run", lambda r: r["hidden"]["not run"]),
    ("Runs with every check passed, %",
     lambda r: 100.0 * (not r["hidden"]["failed"] and not r["hidden"]["not run"])),
    ("Own checks pass, %", lambda r: 100.0 * all(v == "passed" for v in r["own_checks"].values())),
    ("Wall time, hours", lambda r: r["wall_seconds"] / 3600),
    ("API time, hours", lambda r: r["api_seconds"] / 3600),
    ("Cost, $", lambda r: r["cost_usd"]),
    ("Tokens in, new and cached, millions", lambda r: (r["tokens_in"] + r["tokens_cached"]) / 1e6),
    ("Tokens out, thousands", lambda r: r["tokens_out"] / 1e3),
    ("5-hour windows used", lambda r: r["window_share"]),
    ("Sessions", lambda r: r["sessions"]),
    ("Attempts", lambda r: r["attempts"]),
    ("Tasks given up", lambda r: r["given_up"]),
    ("Open findings", lambda r: r["open_findings"]),
    ("Lines of code", lambda r: r["lines"]["code"]),
    ("Lines of tests", lambda r: r["lines"]["tests"]),
]  # fmt: skip


def label(r: dict) -> str:
    more = [f"{r['workers']} workers"] if r.get("workers", 1) > 1 else []
    more += [r["model"]] if r.get("model") else []
    return r["way"] + (f" ({', '.join(more)})" if more else "")


def cell(values: list[float]) -> str:
    if not values:
        return "-"
    middle, low, high = (f"{x:.4g}" for x in (statistics.median(values), min(values), max(values)))
    return middle if low == high else f"{middle} ({low} to {high})"


def comparison(results: list[dict]) -> str:
    text = []
    for name in sorted({r["name"] for r in results}):
        ways: dict[str, list[dict]] = {}
        for r in results:
            if r["name"] == name:
                ways.setdefault(label(r), []).append(r)
        groups = list(dict.fromkeys(g for found in ways.values() for r in found for g in r["groups"]))
        rows = ROWS + [
            (f"- {g}, %", lambda r, g=g: share(r["groups"][g])) for g in groups  # type: ignore[misc]
        ]
        text += [f"## {name}", "", f"| Median (range) | {' | '.join(ways)} |"]
        text += ["|---" * (len(ways) + 1) + "|"]
        text += ["| Runs | " + " | ".join(str(len(found)) for found in ways.values()) + " |"]
        for title, value in rows:
            cells = []
            for found in ways.values():
                numbers = []
                for r in found:
                    with contextlib.suppress(KeyError, TypeError):  # not known for this way
                        if (number := value(r)) is not None:
                            numbers.append(number)
                cells.append(cell(numbers))
            text.append(f"| {title} | {' | '.join(cells)} |")
        early = [(w, r["stopped"]) for w, found in ways.items() for r in found
                 if r.get("stopped", "finished") != "finished"]  # fmt: skip
        text += ["", *[f"- One run of {w} was stopped early: {why[:200]}" for w, why in early], ""]
        few = min(len(found) for found in ways.values())
        text += [
            f"With only {few} run{'s' * (few != 1)} of a way, this cannot show that one way is "
            "better: two runs of the same way also differ, and a difference inside the ranges may "
            "be chance. It also says nothing about other kinds or sizes of project.",
            "",
        ]
    return "\n".join(text)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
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
    p.add_argument("--workers", type=int, default=1, help="tasks at the same time, for v0.2")
    p.add_argument("--cap", type=float, default=25.0, help="stop at this estimated cost, in dollars")
    p.add_argument("--stop-at", type=float, default=0.8, help="share of the 5-hour window")
    p.add_argument("--model", default=parse("").roles["escalation"].model, help="for claude")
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
    p.set_defaults(run_it=lambda a: print(comparison(
        [json.loads((f / "result.json").read_text(encoding="utf-8")) for f in a.folders])))  # fmt: skip
    args = parser.parse_args()
    args.run_it(args)


if __name__ == "__main__":
    main()
