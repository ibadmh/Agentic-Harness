"""The gate: checks side by side, checks that come back on, and reports that hide nothing."""

import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import CONFIG, LocalSandbox, task, write

from agentic_harness import gate as gate_module
from agentic_harness.config import parse
from agentic_harness.context import FAILURE_CHARS, shorten_log
from agentic_harness.gate import Failure, Gate, Verdict, acceptance_commands
from agentic_harness.network import SandboxError
from agentic_harness.sandbox import Output
from agentic_harness.state import Case, Run

RULE = '[[gate.acceptance]]\npattern = "*test_*"\nrun = "ls {files}"\n'


def settings(*checks: str, parallel: int = 4, rule: str = RULE) -> str:
    """Each check is `name: command`, and may continue with more settings on new lines."""
    text = f"[gate]\nparallel_checks = {parallel}\n{rule}"
    for check in checks:
        first, _, more = check.partition("\n")
        name, _, command = first.partition(": ")
        text += f"[[gate.checks]]\nname = '{name}'\nrun = '''{command}'''\n{more}\n"
    return text


class Box(LocalSandbox):
    """Takes `work` as the real sandbox does, and remembers what ran, where and when."""

    def __init__(self, work: Path):
        super().__init__(work)
        self.ran: list[str] = []
        self.folders: list[Path | None] = []
        self.active: set[str] = set()
        self.beside: dict[str, set[str]] = {}  # what was running when each command started
        self.guard = threading.Lock()

    def check(self, script: str, log: Path, *, work: Path | None = None) -> Output:
        with self.guard:
            self.ran.append(script)
            self.folders.append(work)
            self.beside[script] = set(self.active)
            self.active.add(script)
        try:
            if "BOOM" in script:
                raise SandboxError("docker run: no daemon")
            if "HANGS" in script:
                return Output(137, "so far", timed_out=True)
            out = LocalSandbox(work or self.work).check(script, log)
            log.write_text(out.text)
            return out
        finally:
            with self.guard:
                self.active.remove(script)

    def overlapped(self, *scripts: str) -> bool:
        return any(self.beside[a] & (set(scripts) - {a}) for a in scripts)


@pytest.fixture
def gated(make):
    def build(*checks: str, parallel: int = 4, rule: str = RULE) -> tuple[Gate, Box]:
        engine, _ = make(config=settings(*checks, parallel=parallel, rule=rule))
        (engine.repo.work / "test_a.py").write_text("def test_a():\n    assert True\n")
        engine.repo.stage()
        box = Box(engine.repo.work)
        engine.gate.sandbox = box
        return engine.gate, box

    return build


def events(gate: Gate) -> str:
    return (gate.run.dir / "events.jsonl").read_text()


# -- side by side --------------------------------------------------------------------------------


def test_checks_run_side_by_side_and_all_failures_are_reported(gated):
    gate, box = gated("one: sleep 0.5; echo first; exit 1", "two: sleep 0.4; echo second; exit 2")
    verdict = gate.check(task("a"), "a-1")
    assert box.overlapped(*box.ran)
    assert verdict.names() == ["one", "two"]  # in the order of the settings
    assert "first" in verdict.report() and "second" in verdict.report()
    assert (gate.run.dir / "logs" / "a-1-one.log").read_text().strip() == "first"


def test_one_worker_checks_the_work_folder_itself(gated):
    gate, box = gated("one: touch made", "two: test -f made", parallel=1)
    assert gate.check(task("a"), "a-1").passed
    assert box.folders == [None, None, None] and not box.overlapped(*box.ran)


def test_a_check_cannot_disturb_another_through_its_files(gated):
    # `writer` breaks the source while `reader` is reading it, and leaves a file behind.
    gate, box = gated(
        "writer: echo broken > test_a.py; touch made; sleep 0.5",
        "reader: sleep 0.3; grep -q assert test_a.py && ! test -e made",
    )
    assert gate.check(task("a"), "a-1").passed
    assert box.overlapped(*box.ran)
    work = gate.repo.work
    assert "assert" in (work / "test_a.py").read_text() and not (work / "made").exists()
    assert not list((gate.run.dir / "checks").glob("*"))


def test_a_copy_has_installed_packages_and_keeps_links_as_links(gated, tmp_path):
    (tmp_path / "secret").write_text("host file")
    gate, box = gated("one: test -f node_modules/tool && test -L link && chmod 500 locked")
    work = gate.repo.work
    (work / ".gitignore").write_text("node_modules\n")
    (work / "node_modules").mkdir()
    (work / "node_modules" / "tool").touch()
    (work / "locked").mkdir()
    (work / "locked" / "file").touch()
    (work / "link").symlink_to(tmp_path)
    assert gate.check(task("a"), "a-1").passed
    # Not even a folder that a check locked stays behind, and nothing outside was touched.
    assert not list((gate.run.dir / "checks").glob("*"))
    assert (tmp_path / "secret").read_text() == "host file"


def test_without_a_copy_a_check_runs_alone_in_the_work_folder(gated, monkeypatch):
    gate, box = gated("one: true", "two: exit 1")
    monkeypatch.setattr(gate_module, "copy_tree", lambda source, target: False)
    assert gate.check(task("a"), "a-1").names() == ["two"]
    assert box.folders == [None] * 3 and not box.overlapped(*box.ran)
    assert "checks_not_copied" in events(gate)


def test_a_timeout_does_not_stop_or_hide_the_others(gated):
    gate, box = gated("slow: HANGS", "bad: echo wrong; exit 1", "good: true")
    verdict = gate.check(task("a"), "a-1")
    assert verdict.names() == ["slow", "bad"] and verdict.timed_out
    assert len(box.ran) == 4
    assert "slow: ran out of time" in verdict.report() and "wrong" in verdict.report()
    assert "memory" not in verdict.report()  # stopping a container also gives exit code 137


def test_a_stop_during_the_copy_starts_no_check(gated, monkeypatch):
    gate, box = gated("one: BOOM", "two: true")
    copy, failed = gate_module.copy_tree, threading.Event()

    def slow(source: Path, target: Path) -> bool:
        if target.name != "1":  # everything but `one`, after the task's own tests
            assert failed.wait(5)
            time.sleep(0.2)
        return copy(source, target)

    monkeypatch.setattr(gate_module, "copy_tree", slow)
    check = box.check
    monkeypatch.setattr(box, "check", lambda *a, **k: (failed.set(), check(*a, **k))[1])
    with pytest.raises(SandboxError):
        gate.check(task("a"), "a-1")
    assert box.ran == ["BOOM"]


@pytest.mark.parametrize("parallel", [1, 4])
def test_a_sandbox_error_is_raised(gated, parallel):
    gate, _ = gated("one: BOOM", "two: sleep 0.2", parallel=parallel)
    with pytest.raises(SandboxError, match="no daemon"):
        gate.check(task("a"), "a-1")


# -- one browser at a time -----------------------------------------------------------------------


def test_browser_checks_never_overlap(gated):
    gate, box = gated(
        "b1: sleep 0.31\nbrowser = true", "b2: sleep 0.32\nbrowser = true", "other: sleep 0.8"
    )
    shown = task("a")
    shown.cases = [Case("TC-01", how="browser")]
    assert gate.check(shown, "a-1").passed
    accept = "ls test_a.py"
    assert not box.overlapped("sleep 0.31", "sleep 0.32", accept)
    assert box.overlapped("sleep 0.8", "sleep 0.31", "sleep 0.32", accept)


@pytest.mark.parametrize("parallel", [1, 4])
def test_a_browser_check_waits_for_another_process(gated, parallel):
    gate, box = gated("b: true\nbrowser = true", "plain: true", parallel=parallel)
    # A child run's folder leads to the same lock file as its parent's.
    child = Run(gate.run.dir / "children" / "a", gate.run.state)
    lock = Gate(gate.cfg, child, gate.repo, box).browser_lock
    assert lock == gate.browser_lock == gate.run.dir.parent / "browser.lock"
    hold = "import fcntl,sys,time; f=open(sys.argv[1],'w'); fcntl.flock(f,2); print(1,flush=True)"
    other = subprocess.Popen(
        [sys.executable, "-c", hold + "; time.sleep(1)", str(lock)], stdout=subprocess.PIPE
    )
    assert other.stdout and other.stdout.readline()
    start = time.monotonic()
    assert gate.check(task("a"), "a-1").passed
    assert time.monotonic() - start > 0.7
    other.communicate()


# -- paths ---------------------------------------------------------------------------------------


def test_only_the_checks_for_the_changed_files_run(gated):
    gate, box = gated(
        "back: echo b\npaths = ['backend/*']", "front: echo f\npaths = ['web/*', '*.css']",
        "always: echo a",
    )  # fmt: skip

    def ran(changed: list[str] | None) -> str:
        box.ran.clear()
        assert gate.check(task("a"), "a-1", changed).passed
        return "".join(sorted(c[-1] for c in box.ran if c.startswith("echo")))

    assert ran(["backend/app/x.py"]) == "ab"
    assert ran(["web/x.ts", "backend/x.py"]) == "abf"
    assert ran(None) == "abf"
    assert ran(["backend/x.py", "Makefile"]) == "abf"  # no pattern foresaw this file
    assert ran([]) == "a"
    # The task's tests were committed before the build, so they are not in the list of changes.
    tested = task("a")
    tested.acceptance = ["web/test_a.ts"]
    gate.cfg = parse(settings("front: echo f\npaths = ['web/*']", rule=""))
    box.ran.clear()
    assert gate.check(tested, "a-1", []).passed and box.ran == ["echo f"]


# -- checks that failed at the start -------------------------------------------------------------


@pytest.mark.parametrize("parallel", [1, 4])
def test_a_check_that_passes_later_counts_from_the_next_gate_on(gated, parallel):
    gate, box = gated("old: test -f fixed", "good: ! test -f bad", parallel=parallel)
    gate.repo.commit("tests")
    gate.baseline()
    assert gate.run.state.baseline_failing == ["old"]
    assert gate.check(task("a"), "a-1").passed  # still failing, and not counted

    # It passes, but the gate does not, so this code is not kept and proves nothing.
    work = gate.repo.work
    (work / "fixed").touch()
    (work / "bad").touch()
    assert gate.check(task("a"), "a-2").names() == ["good"]
    assert gate.run.state.baseline_failing == ["old"]

    (work / "bad").unlink()
    assert gate.check(task("a"), "a-3").passed
    assert Run.load(gate.run.dir).state.baseline_failing == []
    assert events(gate).count("check_back_on") == 1
    (work / "fixed").unlink()
    assert gate.check(task("a"), "a-4").names() == ["old"]


def test_a_flaky_check_does_not_fail_the_gate_that_switches_it_on(gated):
    gate, box = gated("flaky: test -f ok && rm ok", parallel=1)
    gate.run.state.baseline_failing = ["flaky"]
    (gate.repo.work / "ok").touch()
    assert gate.check(task("a"), "a-1").passed
    assert gate.run.state.baseline_failing == [] and len(box.ran) == 2


def test_an_empty_project_gets_its_protection_back(make, source):
    subprocess.run(["git", "rm", "-q", "test_base.py"], cwd=source, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "empty"],
        cwd=source, check=True,
    )  # fmt: skip
    engine, agent = make(task("a"), task("b", "a"), config=CONFIG)
    agent.then("tester", write(test_a="import a\ndef test_a():\n    assert a.X == 1\n"))
    agent.then("builder", write(a="X = 1\n"))
    agent.then("tester", write(test_b="import b\ndef test_b():\n    assert b.Y == 2\n"))
    agent.then("builder", write(b="Y = 2\n", a="X = 9\n"))  # breaks the first task
    agent.then("builder", write(a="X = 1\n"))
    agent.then("reviewer", lambda work: None)
    engine.execute()
    assert [t.attempts for t in engine.run.state.tasks] == [1, 2]
    assert engine.run.state.baseline_failing == []


# -- the tests of finished tasks -----------------------------------------------------------------


@pytest.mark.parametrize("parallel", [1, 4])
def test_finished_tasks_are_tested_again(gated, monkeypatch, parallel):
    gate, box = gated("unused: true", parallel=parallel)
    done = [task("a"), task("b"), task("a")]
    verdict = gate.finished_tests(done, "review-1")
    assert box.ran == ["ls test_a.py test_b.py"]  # one command, and each file once
    assert verdict.names() == ["finished0"] and "test_b.py" in verdict.report()
    assert gate.finished_tests([], "review-1").passed

    monkeypatch.setattr(gate_module, "FILES_BYTES", 12)
    box.ran.clear()
    assert gate.finished_tests(done, "review-1").names() == ["finished1"]
    assert sorted(box.ran) == ["ls test_a.py", "ls test_b.py"]


def test_finished_tests_leave_no_files_behind(gated):
    leaves = '[[gate.acceptance]]\npattern = "test_*"\nrun = "touch made; ls {files}"\n'
    gate, _ = gated(parallel=1, rule=leaves)
    assert gate.finished_tests([task("a")], "end").passed
    assert not (gate.repo.work / "made").exists()
    assert gate.repo.stage() == ["test_a.py"]  # what was staged still is


def test_a_long_list_of_files_is_split():
    cfg = parse(settings())
    many = task("a")
    many.acceptance = [f"{'d' * 100}/test_{i}.py" for i in range(3000)]
    commands = acceptance_commands(cfg, many)
    # Linux allows 128 KiB for one argument, and the whole command is one.
    assert len(commands) > 1 and max(map(len, commands)) < 131_072
    assert [f for c in commands for f in c.split()[1:]] == many.acceptance


# -- the report ----------------------------------------------------------------------------------


def test_every_failure_survives_in_the_report():
    noise = "a line that says nothing\n" * 2000
    long = f"{noise}E   assert 1 == 2, the first error\n{noise}{{}} failed in 9s"
    verdict = Verdict(
        [
            Failure("back", "pytest -q", Output(1, long.format(3))),
            Failure("types", "mypy", Output(1, "a.py:7: \x1b[31merror\x1b[0m: Bad argument")),
            Failure("front", "npm test", Output(1, long.format(4))),
        ]
    )
    report = verdict.report()
    assert "types: exit code 1" in report and "a.py:7: error: Bad argument" in report
    assert report.count("the first error") == 2
    assert "3 failed in 9s" in report and "4 failed in 9s" in report
    assert FAILURE_CHARS * 0.9 < len(report) <= FAILURE_CHARS and shorten_log(report) == report
    assert len(verdict.report(limit=20_000)) > 15_000


def test_a_passing_test_with_error_in_its_name_is_not_the_first_error():
    noise = "a line that says nothing\n" * 2000
    names = "test_a.py::test_parse_error PASSED\ntest_a.py::TestError PASSED\n0 errors\n"
    log = f"{names}{noise}E   ValueError: the real one\n{noise}end"
    assert "the real one" in Verdict([Failure("t", "pytest", Output(1, log))]).report()


def test_many_failures_with_long_commands_still_fit():
    failures = [Failure(f"c{i}", "x" * 50_000, Output(1, "y" * 9000)) for i in range(20)]
    report = Verdict(failures).report()
    assert len(report) <= FAILURE_CHARS
    assert all(f"c{i}: exit code 1" in report for i in range(20))


def test_a_check_killed_for_memory_is_named():
    verdict = Verdict([Failure("back", "pytest", Output(137, "Killed"))])
    assert "out of memory" in verdict.report() and not verdict.timed_out
