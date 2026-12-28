"""Scoring what was built with the hidden tests, and comparing several results."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import statistics
import sys
import tempfile
import tomllib
from collections.abc import Callable, Iterable, Iterator
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "src"))

from agentic_harness import deps  # noqa: E402
from agentic_harness.claude import measure, read_lines  # noqa: E402
from agentic_harness.config import parse  # noqa: E402
from agentic_harness.repo import Repo, git  # noqa: E402
from agentic_harness.runner import home  # noqa: E402
from agentic_harness.sandbox import DockerSandbox, Output, read_untrusted  # noqa: E402
from agentic_harness.standby import Standby  # noqa: E402
from agentic_harness.state import Run, RunState, write_atomic  # noqa: E402

CODE = {".py", ".js", ".html", ".css", ".sh", ".sql"}


def machine_settings(source: Path) -> str:
    """Only the standby file and the container label: they protect this PC, whatever builds."""
    file = source / "config.toml"
    found = tomllib.loads(file.read_text(encoding="utf-8")) if file.is_file() else {}
    text = ""
    for table, key in (("sandbox", "label"), ("standby", "file")):
        if value := found.get(table, {}).get(key):
            text += f"[{table}]\n{key} = {json.dumps(value)}\n"
    return text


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


@contextlib.contextmanager
def grader(run: Path, image: str) -> Iterator[Callable[[str, Path], Output]]:
    """Runs a script on the copy, in a container without a network and without credentials."""
    config = (run / "config.toml").read_text(encoding="utf-8")
    config += f"\n[sandbox]\nimage = {json.dumps(image)}\n"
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


def last_result(lines: list[str]) -> dict:
    """The last result line of a session, which covers all of it."""
    for line in reversed(lines):
        if line.startswith("{") and '"result"' in line:
            with contextlib.suppress(ValueError):  # a line that was cut off
                data = json.loads(line)
                if data.get("type") == "result":
                    return data
    return {}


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
    results = [found for lines in logs if (found := last_result(lines))]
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
        times = []
        with contextlib.suppress(OSError, ValueError):  # a run that was cut off
            for line in (path / "events.jsonl").read_text(encoding="utf-8").splitlines():
                times.append(datetime.fromisoformat(json.loads(line)["at"]))
        if times:
            facts["wall_seconds"] = round((times[-1] - times[0]).total_seconds())
    return facts


def score(args: argparse.Namespace) -> dict:
    folder, facts = args.folder.expanduser().resolve(), {}
    if (folder / "build.json").is_file():
        facts = json.loads((folder / "build.json").read_text(encoding="utf-8"))
        code, used, out = folder / "repo", args.run, args.out or folder
        branch = args.branch or "main"  # what a build that failed before its first run leaves
        if run := next((folder / "home" / "runs").glob("*/run.json"), None):
            branch = args.branch or json.loads(run.read_text(encoding="utf-8"))["branch"]
            used = used or run.parent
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


def read_result(folder: Path) -> dict:
    return json.loads((folder / "result.json").read_text(encoding="utf-8"))


def comparison(results: list[dict]) -> str:
    text = []
    for name in sorted({r["name"] for r in results}):
        ways: dict[str, list[dict]] = {}
        for r in results:
            if r["name"] == name:
                ways.setdefault(label(r), []).append(r)
        groups = list(
            dict.fromkeys(g for found in ways.values() for r in found for g in r["groups"])
        )
        rows = ROWS + [
            (f"- {g}, %", lambda r, g=g: share(r["groups"][g]))
            for g in groups  # type: ignore[misc]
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
