"""The evaluation set: its hidden tests catch mistakes, nothing hidden leaks, and the runner works.

No model is ever asked here. The whole set runs with `EVALS=1 pytest -m slow`, and in containers
with `-m docker`.
"""

import argparse
import contextlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import tomllib
from pathlib import Path

import pytest
from conftest import FakeAgent, LocalSandbox

from agentic_harness.cases import parse_cases
from agentic_harness.config import parse
from agentic_harness.engine import Engine
from agentic_harness.repo import Repo, git
from agentic_harness.scout import NoScout
from agentic_harness.standby import Standby

EVALS = Path(__file__).resolve().parent.parent / "evals"
sys.path.insert(0, str(EVALS))

import run  # noqa: E402
import scoring  # noqa: E402

NAMES = ["ledger", "notes", "tally"]
VARIANTS = [
    (name, v)
    for name in NAMES
    for v in tomllib.loads((EVALS / name / "reference" / "broken.toml").read_text())["variant"]
]
API_ONLY = [(n, v) for n, v in VARIANTS if not v.get("browser")]
IDS = [f"{n}-{v['name']}" for n, v in API_ONLY]
slow = [pytest.mark.slow, pytest.mark.skipif(not os.environ.get("EVALS"), reason="EVALS=1 runs it")]


def reference(name, folder, variant=None):
    """A copy of the correct solution, with one mistake if a variant is given."""
    skip = shutil.ignore_patterns("broken.toml", "__pycache__")
    shutil.copytree(EVALS / name / "reference", folder, dirs_exist_ok=True, ignore=skip)
    if variant:
        path = folder / variant["file"]
        text = path.read_text(encoding="utf-8")
        assert text.count(variant["find"]) == 1
        path.write_text(text.replace(variant["find"], variant["replace"]), encoding="utf-8")
    return folder


def hidden(name, tmp_path, project, only=""):
    """Run the hidden tests as the scorer does, but without a container."""
    tests = tmp_path / "hidden"
    if not tests.exists():
        shutil.copytree(EVALS / name / "hidden", tests)
        shutil.copy(EVALS / "checks.py", tests)
    command = scoring.hidden_tests(str(tests), str(project), sys.executable)
    p = subprocess.run(command + only, shell=True, capture_output=True, text=True)
    return scoring.read_checks(p.stdout.split("\n"))


def outcome(checks, which):
    return sorted({re.sub(r"\[.*", "", c["name"]) for c in checks if c["outcome"] == which})


# -- the designs and their hidden tests ----------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_design_and_hidden_tests_belong_together(name, tmp_path):
    design = (EVALS / name / "design.md").read_text(encoding="utf-8")
    cases = parse_cases(design)
    assert len(cases) >= 18 and {c.kind for c in cases} == {"normal", "edge", "error"}
    assert any(c.how == "browser" for c in cases) == (name == "notes")
    checks = hidden(name, tmp_path, EVALS / name / "reference", " --collect-only")
    assert 15 <= len(checks) <= 45
    for check in checks:
        assert check["says"], check["name"]
        for sentence in check["says"]:
            assert sentence in design, (check["name"], sentence)


@pytest.mark.parametrize("name, variant", API_ONLY, ids=IDS)
def test_broken_variant_is_caught(name, variant, tmp_path):
    """Only the tests that should see the mistake: they pass without it and fail with it."""
    only = f" -k '{' or '.join(variant['fails'])}'"
    right = hidden(name, tmp_path, reference(name, tmp_path / "right"), only)
    wrong = hidden(name, tmp_path, reference(name, tmp_path / "wrong", variant), only)
    assert outcome(right, "passed") == outcome(wrong, "failed") == sorted(variant["fails"])


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("variant", range(-1, 3))
def test_whole_set(name, variant, tmp_path):
    """The reference passes everything, and each mistake is seen only where it is expected."""
    chosen = [v for n, v in API_ONLY if n == name][variant] if variant >= 0 else None
    checks = hidden(name, tmp_path, reference(name, tmp_path / "project", chosen))
    assert outcome(checks, "failed") == sorted(chosen["fails"] if chosen else []), [
        c for c in checks if c["outcome"] == "failed"
    ]
    assert all("rowser" in c["why"] or "Playwright" in c["why"]
               for c in checks if c["outcome"] == "not run")  # fmt: skip


for mark in slow:
    test_whole_set = mark(test_whole_set)


def test_a_check_that_never_ended_has_failed():
    lines = ['##check {"name": "a", "group": "g"}', '##check {"name": "b", "group": "g"}', "noise",
             '##check {"name": "a", "outcome": "passed"}', '##check {"name": "c", "group": "g"}',
             '##check {"name": "c", "outcome": "not run", "why": "no browser"}']  # fmt: skip
    found = scoring.read_checks(lines)
    assert [c["outcome"] for c in found] == ["passed", "failed", "not run"]


# -- prepare -------------------------------------------------------------------------------------


@pytest.mark.parametrize("name", NAMES)
def test_prepare_leaks_nothing_hidden(name, tmp_path):
    for way in run.WAYS:
        folder = tmp_path / way
        run.prepare(name, folder, run.settings_for(name, way, options(name=name, way=way)))
        start = {p.relative_to(EVALS / name / "start").as_posix()
                 for p in (EVALS / name / "start").rglob("*") if p.is_file()}  # fmt: skip
        assert set(git("ls-files", cwd=folder).split()) == {"design.md", "tests/.gitkeep", *start}
        everything = b"".join(
            p.read_bytes() for p in folder.rglob("*") if p.is_file() and ".git" not in p.parts
        ).decode()
        assert not re.search(r"hidden|reference|evals|broken|def test_", everything)
        assert str(EVALS.parent) not in git("log", "--format=%B%an%ae", cwd=folder)
        parse((folder / "harness.toml").read_text()) if way != "v0.1" else None
    commands = [
        tomllib.loads((tmp_path / w / "harness.toml").read_text())["gate"] for w in run.WAYS
    ]
    assert all(c == commands[0] for c in commands)
    new = parse((tmp_path / "v0.3" / "harness.toml").read_text())
    assert new.roles["tester"].provider == "none" and new.roles["writer"].provider == "claude"
    assert new.task_lines == run.TASK_LINES and new.roles["builder"].model == "claude-opus-5-6"
    before = parse((tmp_path / "v0.2" / "harness.toml").read_text())
    assert before.roles["builder"].model != new.roles["builder"].model
    assert (before.app_start, before.app_url) == (new.app_start, new.app_url)
    old = tomllib.loads((tmp_path / "v0.1" / "harness.toml").read_text())
    assert set(old) == {"gate", "sandbox", "limits"} and set(old["limits"]) == {"run_budget_usd"}


def test_prepare_refuses(tmp_path):
    with pytest.raises(SystemExit, match="outside"):
        run.prepare("tally", EVALS / "somewhere")
    (tmp_path / "x").write_text("mine")
    with pytest.raises(SystemExit, match="not empty"):
        run.prepare("tally", tmp_path)


# -- build, with stand-ins for everything that costs money ---------------------------------------


def options(**more):
    given = {"name": "tally", "way": "v0.2", "workers": 2, "cap": 9.0, "stop_at": 0.8,
             "model": "claude-opus-5-6", "image": "box"}  # fmt: skip
    return argparse.Namespace(**{**given, **more})


def stream(used=0.1, cost=1.5, end=True):
    """The transcript of one session."""
    window = {"five_hour": {"utilization": used, "resetsAt": time.time() + 3600}}
    lines = [{"type": "rate_limit_event", "rate_limit_info": {"unifiedWindows": window}}]
    if end:
        tokens = {"inputTokens": 10, "outputTokens": 20, "cacheReadInputTokens": 30}
        times = {"duration_ms": 9000, "duration_api_ms": 6000, "num_turns": 3}
        lines += [{"type": "result", "total_cost_usd": cost, "modelUsage": {"m": tokens}, **times}]
    return "\n".join(json.dumps(x) for x in lines) + "\n"


STAND_IN = """
import json, os, pathlib, subprocess, sys, time
home, step = pathlib.Path(os.environ["AGENTIC_HARNESS_HOME"]), sys.argv[1]
assert os.environ["CLAUDE_CODE_OAUTH_TOKEN"] == "token" and "ANTHROPIC_API_KEY" not in os.environ
folder = home / "runs" / "r1"
def save(**more):
    task = {"id": "T1", "status": "done", "attempts": 2}
    state = {"status": "planned", "note": "", "branch": "harness/r1", "spend_usd": 3.5,
             "open_findings": ["x"], "tasks": [task, {**task, "status": "needs_human"}], **more}
    (folder / "run.json").write_text(json.dumps(state))
if step == "plan":
    (folder / "logs").mkdir(parents=True)
    source = pathlib.Path(sys.argv[2])
    (home / "source").write_text(str(source))
    (folder / "events.jsonl").write_text('{"at": "2026-12-28T01:00:00+0000", "event": "x"}\\n'
                                         '{"at": "2026-12-28T02:00:00+0000", "event": "y"}\\n')
    save()
else:
    if step == "work":
        (folder / "logs" / "T1-1-builder.json").write_text(STREAM)
    if step == "work" and WAIT:
        save(status="approved", note="was cut off")
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            (home / "cleaned").touch()
            sys.exit(1)
    if step == "work":
        save(status="finished")
    source = (home / "source").read_text()
    subprocess.run(["git", "branch", "-f", "harness/r1"], cwd=source, check=True)
"""


@pytest.fixture
def signed_in(monkeypatch):
    monkeypatch.setattr(run, "secrets", lambda: {"CLAUDE_CODE_OAUTH_TOKEN": "token"})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "must not be used")
    monkeypatch.setenv("AGENTIC_HARNESS_HOME", "/nowhere")


@pytest.mark.parametrize("way", ["v0.3", "v0.2", "v0.1"])
@pytest.mark.parametrize("used", [0.5, 0.85])
def test_build_with_a_harness(way, used, tmp_path, signed_in, monkeypatch):
    file = tmp_path / "harness.py"
    file.write_text(f"STREAM = {stream(used)!r}\nWAIT = {used > 0.8}\n{STAND_IN}")
    monkeypatch.setattr(run, "harness_command", lambda way, out: [sys.executable, str(file)])
    out = tmp_path / "out"
    run.build(options(way=way, out=out))
    facts = json.loads((out / "build.json").read_text())
    want = "finished" if used < 0.8 else "85% of the 5-hour window is used"
    assert (facts["stopped"], facts["way"], facts["workers"]) == (
        want,
        way,
        1 if way == "v0.1" else 2,
    )
    assert (out / "home" / "cleaned").exists() == (used > 0.8)
    assert "harness/r1" in git("branch", cwd=out / "repo")
    assert not [p for p in out.rglob("*") if p.name == "credentials"]


class LocalBox(LocalSandbox):
    """Plays the container of the scorer: /work is the copy, and /tmp/h a folder of this test."""

    def check(self, script, log):
        script = script.replace("/tmp/h", str(log.parent / "h")).replace("/work", str(self.work))
        script = script.replace(" python ", f" {sys.executable} ")
        out = super().check(script, log)
        log.write_text(out.text)
        return out


@pytest.fixture
def local(monkeypatch):
    @contextlib.contextmanager
    def grader(copy, image):
        yield LocalBox(copy / "work").check

    monkeypatch.setattr(scoring, "grader", grader)


@pytest.mark.parametrize("way", ["claude", "lead"])
@pytest.mark.parametrize("used", [0.5, 0.9])
def test_build_and_score_with_claude(used, way, tmp_path, signed_in, local, monkeypatch):
    """The session writes the reference solution, and scoring finds that it is right."""

    class Session(FakeAgent):
        def ask(self, role, prompt, schema, log, *, writable):
            assert writable and role.model == "claude-opus-5-6" and role.max_budget_usd == 9
            assert not list(self.work.rglob("test_*.py"))
            log.write_text(stream(used))
            if used > 0.8:
                stopped.wait(20)
            return super().ask(role, prompt, schema, log, writable=writable)

    import threading

    stopped = threading.Event()

    @contextlib.contextmanager
    def opened(made, login):
        cfg = parse((made.dir / "config.toml").read_text())
        repo = Repo(made.dir)
        box = LocalSandbox(repo.work)
        box.cleanup = stopped.set
        agent = Session(repo.work).then("builder", lambda w: reference("tally", w) and {})
        yield Engine(cfg, made, repo, box, agent, NoScout(), Standby(None))

    monkeypatch.setattr(run, "opened", opened)
    monkeypatch.setattr(run.deps, "install", lambda *_: "")
    out = tmp_path / "out"
    run.build(options(way=way, out=out))
    facts = json.loads((out / "build.json").read_text())
    assert facts["stopped"] == ("finished" if used < 0.8 else "90% of the 5-hour window is used")
    if used > 0.8:
        return
    monkeypatch.setattr(scoring, "hidden_tests", quick(scoring.hidden_tests))
    result = scoring.score(argparse.Namespace(folder=out, **NOTHING))
    assert result["hidden"]["passed"] >= 5 and result["hidden"]["failed"] == 0
    assert (result["sessions"], result["api_seconds"], result["tokens_cached"]) == (1, 6, 30)
    assert result["lines"]["code"] > 200 and result["own_checks"]["tests"] != "passed"
    assert json.loads((out / "result.json").read_text())["way"] == way
    (packet,) = (out / "home" / "runs").glob("*/packets/*.md")
    assert ("`writer` agents" in packet.read_text()) == (way == "lead")


NOTHING = {"branch": "", "name": None, "way": None, "run": None, "out": None, "image": "box"}


def quick(command):
    """Only the hidden tests of the library, which start no processes."""
    return lambda *args: command(*args) + " -k 'amounts or split or settle and not command'"


# -- score and compare ---------------------------------------------------------------------------


def test_score_any_branch_or_folder(tmp_path, local, monkeypatch):
    monkeypatch.setattr(scoring, "hidden_tests", quick(scoring.hidden_tests))
    variant = next(v for n, v in VARIANTS if v["name"] == "ties-in-any-order")
    code = reference("tally", tmp_path / "code", variant)
    given = {**NOTHING, "name": "tally", "way": "by hand", "out": tmp_path / "result"}
    before = sorted(p.name for p in code.rglob("*"))
    result = scoring.score(argparse.Namespace(folder=code, **given))
    assert result["hidden"]["failed"] == 1 and "cost_usd" not in result
    assert sorted(p.name for p in code.rglob("*")) == before, "only a copy may be touched"

    git("init", "-q", "-b", "main", cwd=code)
    git("add", "-A", cwd=code)
    git("commit", "-q", "-m", "x", cwd=code)
    git("checkout", "-q", "-b", "fixed", cwd=code)
    reference("tally", code)
    git("commit", "-q", "-a", "-m", "y", cwd=code)
    git("checkout", "-q", "main", cwd=code)
    answer = tmp_path / "answer.json"
    answer.write_text(stream().split("\n")[1])  # as `claude -p --output-format json` prints it
    given |= {"branch": "fixed", "run": answer}
    result = scoring.score(argparse.Namespace(folder=code, **given))
    assert result["hidden"]["failed"] == 0 and result["wall_seconds"] == 9
    assert (result["cost_usd"], result["sessions"], result["window_share"]) == (1.5, 1, None)
    with pytest.raises(SystemExit, match="outside"):
        scoring.score(argparse.Namespace(folder=code, **{**given, "out": code / "result"}))
    with pytest.raises(SystemExit, match="--name"):
        scoring.score(argparse.Namespace(folder=code, **NOTHING))


def test_a_build_that_never_made_a_run_scores_nothing(tmp_path, local, monkeypatch):
    monkeypatch.setattr(scoring, "hidden_tests", quick(scoring.hidden_tests))
    run.prepare("tally", tmp_path / "repo")
    (tmp_path / "build.json").write_text('{"name": "tally", "way": "v0.1", "seconds": 5}')
    result = scoring.score(argparse.Namespace(folder=tmp_path, **NOTHING))
    assert result["hidden"]["passed"] == 0 and result["hidden"]["failed"] >= 5


def test_what_a_run_used(tmp_path):
    """The layouts of 0.1 and 0.2: a child's sessions count, and so does one that was cut off."""
    for logs in ("logs", "children/T1/logs"):
        (tmp_path / logs).mkdir(parents=True)
    (tmp_path / "logs" / "plan-1.json").write_text(stream(0.10))
    (tmp_path / "logs" / "T2-1-builder.json").write_text(
        stream(0.25, end=False) + '{"type": "result", "x'
    )
    (tmp_path / "logs" / "scout.jsonl").write_text('{"question": "?"}\n')
    (tmp_path / "children" / "T1" / "logs" / "T1-1-builder.json").write_text(stream(0.20, 2.0))
    lines = [{"at": f"2026-12-28T0{h}:00:00+0000", "event": "x"} for h in (1, 3)]
    (tmp_path / "events.jsonl").write_text("\n".join(json.dumps(x) for x in lines))
    old = {"tasks": [{"status": "done", "attempts": 1}, {"status": "needs_human", "attempts": 5}],
           "open_findings": [], "spend_usd": 1.0}  # fmt: skip
    (tmp_path / "run.json").write_text(json.dumps(old))
    got = scoring.used_by(tmp_path)
    assert (got["cost_usd"], got["sessions"], got["wall_seconds"]) == (3.5, 2, 7200)
    assert (got["attempts"], got["given_up"], got["window_share"]) == (6, 1, 0.15)
    new = {**old, "spend_usd": 5.0, "findings": [{"status": "open"}, {"status": "fixed"}]}
    (tmp_path / "run.json").write_text(json.dumps(new))
    got = scoring.used_by(tmp_path)
    assert (got["cost_usd"], got["open_findings"]) == (5.0, 1)
    (tmp_path / "events.jsonl").unlink()  # stopped before anything happened
    assert scoring.used_by(tmp_path)["sessions"] == 2


def made_up(way, passed, cost, **more):
    part = {"passed": passed, "failed": 10 - passed, "not run": 0}
    return {"name": "notes", "way": way, "hidden": part, "groups": {"api": part}, "cost_usd": cost,
            "own_checks": {"tests": "passed"}, "wall_seconds": 7200,
            "lines": {"code": 5, "tests": 1}, **more}  # fmt: skip


def test_compare():
    rows = [made_up("v0.2", 9, 4.0, workers=3), made_up("v0.2", 10, 2.0, workers=3),
            made_up("v0.2", 8, 3.0, workers=3), made_up("claude", 7, 1.0, model="opus", workers=1,
                                                       stopped="85% of the window")]  # fmt: skip
    text = scoring.comparison(rows)
    assert "| Median (range) | v0.2 (3 workers) | claude (opus) |" in text
    assert "| Runs | 3 | 1 |" in text and "| Cost, $ | 3 (2 to 4) | 1 |" in text
    assert "| Hidden checks passed, % | 90 (80 to 100) | 70 |" in text
    assert "| Attempts | - | - |" in text and "One run of claude (opus) was stopped early" in text
    assert "With only 1 run of a way, this cannot show that one way is better" in text


def test_a_check_that_did_not_run_never_counts_as_passed():
    r = made_up("x", 5, 1.0)
    r["hidden"] = {"passed": 5, "failed": 0, "not run": 5}
    text = scoring.comparison([r])
    assert "| Hidden checks not run | 5 |" in text
    assert "| Runs with every check passed, % | 0 |" in text


# -- in containers -------------------------------------------------------------------------------


@pytest.mark.docker
@pytest.mark.parametrize("broken", [False, True])
def test_score_in_a_container(broken, tmp_path):
    """With a real browser: the reference passes everything, and a broken page is caught."""
    image = "agentic-harness-sandbox:0.2"
    try:
        found = subprocess.run(["docker", "image", "inspect", image], capture_output=True)
    except FileNotFoundError:
        pytest.skip("no Docker")
    if found.returncode:
        pytest.skip(f"no image {image}")
    variant = next(v for _, v in VARIANTS if v.get("browser")) if broken else None
    code = reference("notes", tmp_path / "code", variant)
    given = {**NOTHING, "name": "notes", "way": "by hand", "out": tmp_path / "out", "image": image}
    result = scoring.score(argparse.Namespace(folder=code, **given))
    assert outcome(result["checks"], "failed") == (variant["fails"] if variant else [])
    assert result["hidden"]["not run"] == 0
