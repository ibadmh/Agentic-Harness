"""The parts of 0.2 working together, with scripted models."""

import json
import os
import socket
import subprocess
import sys

import fake_run
import pytest
from conftest import CONFIG, task, write
from test_children import THREE

from agentic_harness.app import PNG
from agentic_harness.config import ConfigError, parse
from agentic_harness.report import report_text
from agentic_harness.state import DONE, NEEDS_HUMAN, Case, Run

GOOD_A = "def f():\n    return 1\n"
TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
WEAK = "def test_f():\n    pass\n"


def nothing(_work):
    return None


def test_a_warning_about_the_tests_outlives_the_build(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=WEAK)).then("tester", write(test_a=WEAK))
    agent.then("builder", write(a=GOOD_A, extra="x = 1\n")).then("reviewer", nothing)
    engine.execute()
    note = engine.run.state.tasks[0].note
    assert "passed before the code was written" in note and "Also changed: extra.py" in note


def test_a_build_runs_only_the_checks_its_files_call_for(make):
    config = CONFIG.replace(
        "[[gate.acceptance]]",
        '[[gate.checks]]\nname = "docs"\nrun = "true"\npaths = ["docs/*"]\n'
        '[[gate.checks]]\nname = "code"\nrun = "true"\npaths = ["*.py"]\n[[gate.acceptance]]',
    )
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", nothing)
    ran = []
    check = engine.sandbox.check
    engine.sandbox.check = lambda script, log, **w: (ran.append(log.name), check(script, log))[1]
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert "a-1-builder-code.log" in ran and "a-1-builder-docs.log" not in ran


def test_reviews_run_as_the_work_goes_and_see_only_what_is_new(make):
    config = CONFIG + "\n[limits]\nreview_every = 1\n"
    engine, agent = make(task("a"), task("b"), config=config)
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", nothing)  # after a; after b comes the last review
    agent.then("tester", write(test_b=TEST_A.replace("import f", "import f as g, f")))
    agent.then("tester", nothing)  # they pass before the build, which is sent back once
    agent.then("builder", write(b=GOOD_A)).then("reviewer", nothing)
    engine.execute()
    assert not agent.script
    events = [json.loads(x) for x in (engine.run.dir / "events.jsonl").read_text().splitlines()]
    assert [e["milestone"] for e in events if e["event"] == "reviewed"] == [True, False]


def test_three_workers_build_review_and_finish_a_whole_run(make, tmp_path):
    """Real child processes and real merges, with a review between them and one at the end."""
    config = THREE.replace("workers = 3", "workers = 3\nreview_every = 2")
    config += '\n[sandbox]\nmemory = "1m"\n'
    engine, _ = make(task("a"), task("b"), task("c", "a", "b"), config=config)
    engine.run.state.status = "approved"
    engine.run.save()
    lab = tmp_path / "lab"
    lab.mkdir()
    env = {**os.environ, "LAB": str(lab), "AGENTIC_HARNESS_HOME": str(tmp_path / "home")}
    command = [sys.executable, fake_run.__file__, "parent", str(engine.run.dir)]
    p = subprocess.run(command, env=env, capture_output=True, text=True, timeout=90)
    assert p.returncode == 0, p.stdout + p.stderr
    state = Run.load(engine.run.dir).state
    assert state.status == "finished" and [t.status for t in state.tasks] == [DONE] * 3
    assert state.reviewed and state.spend_usd == 8
    sessions = (lab / "sessions.log").read_text().splitlines()
    assert [s.split()[1] for s in sessions[4:]] == ["reviewer", "tester", "builder", "reviewer"]
    progress = (engine.run.dir / "progress.md").read_text()
    assert [progress.count(f"{x} Add {x}: built") for x in "abc"] == [1, 1, 1]


def test_a_long_failure_is_summed_up_by_the_local_model_and_logged(make, capsys):
    class Scout:
        read = ""

        def shorten(self, log):
            self.read = log
            return "a.py: line 1"

        def take(self):
            return {"model": "small", "purpose": "summary", "log_chars": len(self.read),
                    "seconds": 3.0, "tokens_in": 900, "tokens_out": 20, "calls": 1}  # fmt: skip

    engine, agent = make(task("a"))
    engine.scout = scout = Scout()
    long = TEST_A + "    print('x' * 60000)\n    assert f() == 2\n"
    agent.then("tester", write(test_a=long.replace("== 1", "in (1, 2)")))
    agent.then("builder", write(a=GOOD_A)).then("builder", write(a=GOOD_A.replace("1", "2")))
    agent.then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE and 6000 < len(scout.read) <= 24_000
    assert "Summary by a small model, may be wrong:\na.py: line 1" in agent.prompts[2][1]
    line = json.loads((engine.run.dir / "logs" / "scout.jsonl").read_text())
    assert (line["role"], line["task"], line["tokens_in"]) == ("builder", "a", 900)
    assert "local model  builder a  summary  3s  900 in / 20 out" in capsys.readouterr().out


def test_an_objection_is_kept_when_the_checks_pass(make):
    engine, agent = make(task("a"))

    def build(work):
        write(a=GOOD_A)(work)
        return {"test_problem": "The test wants 1, the task says 2."}

    agent.then("tester", write(test_a=TEST_A)).then("builder", build).then("reviewer", nothing)
    engine.execute()
    assert "the task says 2" in engine.run.state.tasks[0].note
    assert "the task says 2" in agent.prompts[-1][1]


def test_a_builder_is_told_which_checks_do_not_count(make):
    config = CONFIG.replace(
        "[[gate.acceptance]]", '[[gate.checks]]\nname = "old"\nrun = "false"\n[[gate.acceptance]]'
    )
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", nothing)
    engine.execute()
    assert "- `false` (failed before this work began" in agent.prompts[1][1]


def test_files_that_git_ignores_are_reported(make):
    def build(work):
        write(a=GOOD_A)(work)
        (work / ".gitignore").write_text("secret.txt\n")
        (work / "secret.txt").write_text("needed\n")

    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("builder", build).then("reviewer", nothing)
    engine.execute()
    assert "not in the result: secret.txt" in engine.run.state.tasks[0].note


def test_a_half_finished_merge_is_undone_at_the_start(make):
    engine, agent = make(task("a"))
    (engine.repo.git_dir / "index.lock").write_text("")
    (engine.repo.work / "half.py").write_text("x\n")
    agent.then("tester", write(test_a=TEST_A)).then("builder", write(a=GOOD_A))
    agent.then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert "half.py" not in engine.repo.files()


def test_a_task_starts_with_the_packages_of_the_committed_files(make):
    config = CONFIG.replace("[gate]", '[gate]\nsetup = ["true"]\nsetup_inputs = ["needs.txt"]', 1)
    engine, agent = make(task("a"), task("b"), config=config + "\n[limits]\nretries = 0\n")
    installed = []
    setup = engine.sandbox.setup

    def count(script, log):
        path = engine.repo.work / "needs.txt"
        installed.append(path.read_text() if path.exists() else "")
        return setup(script, log)

    engine.sandbox.setup = count

    def wrong(work):
        (work / "needs.txt").write_text("bad")

    agent.then("tester", write(test_a=TEST_A)).then("builder", wrong).then("escalation", wrong)
    seen = []
    agent.then("tester", lambda work: (seen.extend(installed), write(test_b=TEST_A)(work))[1])
    agent.then("builder", write(a=GOOD_A)).then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == NEEDS_HUMAN
    assert engine.run.state.tasks[1].status == DONE
    digest = engine.run.state.setup_hash
    assert (engine.run.dir / "packages" / digest).is_dir() and seen[0] == "" and "bad" in seen


def test_two_checks_cannot_share_a_name():
    with pytest.raises(ConfigError, match="more than one check is named x"):
        parse('[gate]\nchecks = [{name = "x", run = "a"}, {name = "x", run = "b"}]')


def test_the_newest_review_is_reported(make):
    engine, _ = make(task("a"))
    for n in (2, 10):
        answer = {"summary": f"review number {n}", "findings": []}
        (engine.run.dir / f"review-{n}.json").write_text(json.dumps(answer))
    assert "review number 10" in report_text(engine.run)


# An app with a page, and a test that opens it and saves a picture as the browser would.

SHOW = """
import pathlib, urllib.request

def test_tc_01():
    page = urllib.request.urlopen("URL/page.html").read()
    assert b"hello" in page
    SAVE
"""
SAVE = f"""folder = pathlib.Path(".harness/shots")
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "TC-01.png").write_bytes({PNG!r})"""


def with_app(make, lanes=1):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    # Without `all`, which would run the browser test with no app beside it.
    config = "[gate]\n[[gate.acceptance]]" + CONFIG.split("[[gate.acceptance]]")[1]
    config = config.replace("[gate]", f"[gate]\nparallel_checks = {lanes}", 1)
    start = f"exec {sys.executable} -m http.server {port} --bind 127.0.0.1"
    config += f'\n[app]\nstart = "{start}"\nurl = "{url}"\n[limits]\nretries = 0\n'
    shown = task("a")
    shown.cases = [Case(id="TC-01", feature="page", how="browser")]
    engine, agent = make(shown, config=config)
    return engine, agent, SHOW.replace("URL", url)


def page(work):
    (work / "page.html").write_text("hello")
    write(a=GOOD_A)(work)


@pytest.mark.parametrize("lanes", [1, 3])
def test_a_browser_case_is_tested_with_the_app_running(make, lanes):
    engine, agent, show = with_app(make, lanes)
    agent.then("tester", write(test_a="# TC-01\n" + show.replace("SAVE", SAVE)))
    agent.then("builder", page).then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE, engine.run.state.tasks[0].note
    assert (engine.run.dir / "shots" / "a" / "TC-01.png").read_bytes() == PNG
    assert not any(f.startswith(".harness") for f in engine.repo.files())


def test_a_browser_case_without_a_screenshot_does_not_pass(make):
    engine, agent, show = with_app(make)
    agent.then("tester", write(test_a="# TC-01\n" + show.replace("SAVE", "")))

    def forge(work):  # a picture from the session proves nothing
        page(work)
        (work / ".harness" / "shots").mkdir(parents=True)
        (work / ".harness" / "shots" / "TC-01.png").write_bytes(PNG)

    agent.then("builder", forge).then("escalation", page)
    engine.execute()
    stuck = engine.run.state.tasks[0]
    assert stuck.status == NEEDS_HUMAN and stuck.history[0]["checks"] == ["screenshots"]
    assert "TC-01" in stuck.note
