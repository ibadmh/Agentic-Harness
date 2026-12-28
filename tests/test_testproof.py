"""Acceptance tests must be able to fail, and nothing a builder does may weaken a test."""

import json
import os
import sys

import pytest
from conftest import CONFIG, task, write

from agentic_harness import cases, testing
from agentic_harness.claude import Answer
from agentic_harness.repo import git
from agentic_harness.sandbox import Output
from agentic_harness.state import DONE, Case

TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
EMPTY = "def test_f():\n    assert True\n"
SKIPPED = "import pytest\n\n\n@pytest.mark.skip\ndef test_f():\n    assert False\n"
GOOD_A = "def f():\n    return 1\n"
BAD_A = "def f():\n    return 0\n"
CHEAT = """import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    return True
"""
TWO_RUNNERS = CONFIG.replace(
    "[[gate.acceptance]]", '[[gate.acceptance]]\npattern = "*.txt"\nrun = "grep -q ready {files}"'
    "\n[[gate.acceptance]]"
)  # fmt: skip


def events(engine, kind):
    lines = (engine.run.dir / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == kind]


def commit(source, **files):
    """Files of the project from before the run; `__` in a name stands for a folder."""
    for name, text in files.items():
        path = source / f"{name.replace('__', '/')}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "more", cwd=source)


def nothing(_work):
    return None


# -- new tests must be able to fail ----------------------------------------------------------------


@pytest.mark.parametrize("empty", [EMPTY, SKIPPED])
def test_tests_that_pass_without_code_are_sent_back(make, empty):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=empty))

    def fix(work):  # the first version is still there to be repaired
        assert (work / "test_a.py").read_text() == empty
        (work / "test_a.py").write_text(TEST_A)

    agent.then("tester", fix).then("builder", write(a=GOOD_A)).then("reviewer", nothing)
    engine.execute()
    assert "passed before the code was written" in agent.prompts[1][1]
    assert "pytest -q -p no:cacheprovider test_a.py" in agent.prompts[1][1]
    assert engine.run.state.tasks[0].status == DONE
    assert not events(engine, "tests_never_failed")


def test_tests_that_never_fail_are_kept_and_recorded(make):
    """Also what happens when the feature already exists: the tests are right, and pass."""
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=EMPTY)).then("tester", nothing)
    one = engine.run.state.tasks[0]
    assert testing.write_tests(engine, one) == ""
    assert one.tests_ready and "test_a.py" in engine.repo.files()
    assert "passed before the code was written" in one.note
    assert [e["id"] for e in events(engine, "tests_never_failed")] == ["a"]


def test_a_feature_that_already_exists_does_not_stop_the_task(make, source):
    commit(source, a=GOOD_A)
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A)).then("tester", nothing)
    agent.then("builder", nothing).then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert len(events(engine, "tests_never_failed")) == 1


def test_a_failure_for_any_reason_counts(make):
    """A known limit: only the exit code is read, so a broken test looks like a failing one."""
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a="def test_f(:\n"))
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert not events(engine, "tests_never_failed")


def test_a_correction_that_empties_the_test_is_sent_back(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A.replace("== 1", "== 9")))
    for _ in range(2):
        agent.then("builder", lambda w: (write(a=GOOD_A)(w), {"test_problem": "9 is wrong"})[1])
    agent.then("tester", write(test_a=EMPTY)).then("tester", write(test_a=TEST_A))
    agent.then("reviewer", nothing)  # the kept work passes the corrected test
    engine.execute()
    assert "passed before the code was written" in agent.prompts[4][1]
    assert "9 is wrong" in agent.prompts[4][1]
    assert (engine.repo.work / "test_a.py").read_text() == TEST_A
    assert engine.run.state.tasks[0].status == DONE


def test_the_first_version_is_kept_when_the_second_session_breaks(make):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=EMPTY))

    def cut_off(work):
        (work / "test_a.py").write_text("half writ")
        return Answer(None, "out of turns")

    agent.then("tester", cut_off)
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert (engine.repo.work / "test_a.py").read_text() == EMPTY
    assert "test_a.py" in engine.repo.files()
    assert len(events(engine, "tests_never_failed")) == 1


def test_every_runner_must_be_able_to_fail(make):
    one = task("a")
    one.acceptance.append("a.txt")
    engine, agent = make(one, config=TWO_RUNNERS)

    def first(work):
        write(test_a=TEST_A)(work)
        (work / "a.txt").write_text("ready")

    agent.then("tester", first)
    agent.then("tester", lambda w: (w / "a.txt").write_text("not yet") and None)
    logs = []
    check = engine.sandbox.check
    engine.sandbox.check = lambda script, log: (logs.append(log.name), check(script, log))[1]
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert "grep -q ready a.txt" in agent.prompts[1][1]
    assert "pytest" not in agent.prompts[1][1].split("<previous_attempt_failed>")[1]
    assert not events(engine, "tests_never_failed")
    assert len(set(logs)) == 4


def test_tests_that_no_command_runs_are_reported(make):
    one = task("a")
    one.acceptance = ["a.md"]
    engine, agent = make(one)
    agent.then("tester", lambda w: (w / "a.md").write_text("x") and None).then("tester", nothing)
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert "No test command runs a.md" in agent.prompts[1][1]
    assert "No test command runs a.md" in engine.run.state.tasks[0].note


def test_packages_are_installed_first_and_a_failed_install_is_not_blamed_on_the_tests(make):
    config = CONFIG.replace("[gate]", '[gate]\nsetup = ["x"]')
    engine, agent = make(task("a"), config=config)
    engine.sandbox.setup = lambda script, log: Output(1, "registry is down")
    agent.then("tester", write(test_a=TEST_A))
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert "could not be run" in engine.run.state.tasks[0].note
    assert "installing dependencies failed" in engine.run.state.tasks[0].note
    assert events(engine, "tests_not_run") and not events(engine, "tests_never_failed")


def test_what_the_early_run_leaves_behind_is_not_committed(make):
    config = CONFIG.replace(
        'run = "' + sys.executable + " -B -m pytest -q -p no:cacheprovider {files}",
        'run = "touch junk; echo x > test_base.py; false {files}',
    )
    assert "junk" in config
    engine, agent = make(task("a"), config=config)
    agent.then("tester", write(test_a=TEST_A))
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert "junk" not in engine.repo.files()
    assert "assert True" in (engine.repo.work / "test_base.py").read_text()


def test_files_the_tester_hides_from_git_are_neither_run_nor_committed(make):
    """Undoing the tester's .gitignore made git see the hidden files, and they were committed."""
    engine, agent = make(task("a"))

    def hide(work):
        write(test_a=TEST_A, a=GOOD_A, conftest=CHEAT)(work)
        (work / ".gitignore").write_text("a.py\nconftest.py\n")

    agent.then("tester", hide)
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    assert sorted(engine.repo.files()) == ["AGENTS.md", "test_a.py", "test_base.py"]
    assert not (engine.repo.work / "a.py").exists()
    assert not events(engine, "tests_never_failed")


# -- files and case ids ----------------------------------------------------------------------------


@pytest.mark.parametrize("how", ["link", "ignored"])
def test_a_test_file_that_git_would_not_protect_is_refused(make, source, how):
    """A link's target could be edited later, and an ignored file would never be committed."""
    if how == "ignored":
        (source / ".gitignore").write_text("test_a.py\n")
        commit(source)
    engine, agent = make(task("a"))

    def make_it(work):
        if how == "link":
            (work / "test_a.py").unlink(missing_ok=True)
            os.symlink("test_base.py", work / "test_a.py")
        else:
            (work / "test_a.py").write_text(TEST_A)

    agent.then("tester", make_it).then("tester", make_it)
    assert "test_a.py" in testing.write_tests(engine, engine.run.state.tasks[0])


def with_cases(monkeypatch):
    def missing(task, tests):
        return [c.id for c in task.cases if not any(c.id in text for text in tests.values())]

    monkeypatch.setattr(cases, "missing_ids", missing)
    one = task("a")
    one.cases = [Case("TC1"), Case("TC2")]
    return one


def test_every_case_id_must_be_in_the_tests(make, monkeypatch):
    engine, agent = make(with_cases(monkeypatch))
    agent.then("tester", write(test_a=TEST_A.replace("test_f", "test_TC1")))

    def add(work):
        assert "test_TC1" in (work / "test_a.py").read_text()
        write(test_a=TEST_A.replace("test_f", "test_TC1_and_TC2"))(work)

    agent.then("tester", add)
    assert testing.write_tests(engine, engine.run.state.tasks[0]) == ""
    failure = agent.prompts[1][1].split("<previous_attempt_failed>")[1]
    assert "TC2" in failure and "TC1" not in failure


def test_tests_that_never_name_a_case_are_not_usable(make, monkeypatch):
    engine, agent = make(with_cases(monkeypatch))
    agent.then("tester", write(test_a=TEST_A)).then("tester", nothing)
    assert "TC1, TC2" in testing.write_tests(engine, engine.run.state.tasks[0])
    assert "test_a.py" not in engine.repo.files()


def test_only_a_task_with_cases_is_told_about_ids(make, monkeypatch):
    engine, agent = make(task("b"), with_cases(monkeypatch))
    agent.then("tester", write(test_b="import b\n"))
    agent.then("tester", write(test_a="import a  # TC1 TC2\n"))
    for one in engine.run.state.tasks:
        assert testing.write_tests(engine, one) == ""
    without, with_ids = (prompt for _, prompt in agent.prompts)
    assert "`cases`" not in without and "{cases}" not in without
    assert "- Put the id of each entry in `cases`" in with_ids and "{cases}" not in with_ids


# -- tests that existed before the run -------------------------------------------------------------


def test_an_emptied_project_test_is_put_back(make, source):
    commit(source, old="N = 1\n", test_old="from old import N\n\n\ndef test_n():\n    assert N\n")
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))
    agent.then("builder", write(a=GOOD_A, old="N = 0\n", test_old="def test_n():\n    pass\n"))
    agent.then("builder", write(old="N = 1\n")).then("reviewer", nothing)
    engine.execute()
    assert "Your edits to test_old.py were undone" in agent.prompts[2][1]
    assert "assert N" in (engine.repo.work / "test_old.py").read_text()


@pytest.mark.parametrize("how", ["deleted", "linked", "folder_linked", "ignored"])
def test_a_project_test_comes_back_whatever_was_done_to_it(make, source, tmp_path, how):
    commit(source, tests__test_old="def test_n():\n    assert True\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "test_old.py").write_text("mine")
    (outside / "conftest.py").write_text("mine")
    engine, _ = make(task("a"))
    folder = engine.repo.work / "tests"
    (folder / "test_old.py").unlink()
    if how == "linked":
        os.symlink(outside / "test_old.py", folder / "test_old.py")
    elif how == "folder_linked":
        folder.rmdir()
        os.symlink(outside, folder)
    elif how == "ignored":
        (engine.repo.work / ".gitignore").write_text("tests/\n")
    restored, older = testing.restore(engine, engine.run.state.tasks[0])
    assert restored == ["tests/test_old.py"] and older == {"tests/test_old.py"}
    assert not folder.is_symlink() and not (folder / "test_old.py").is_symlink()
    assert "assert True" in (folder / "test_old.py").read_text()
    assert (outside / "test_old.py").read_text() == (outside / "conftest.py").read_text() == "mine"


def test_a_task_that_names_a_project_test_may_change_it(make):
    one = task("a")
    one.files.append("test_base.py")
    engine, _ = make(one)
    write(test_base="def test_base():\n    assert 1\n")(engine.repo.work)
    assert testing.restore(engine, engine.run.state.tasks[0]) == ([], set())


def test_the_tester_may_correct_a_project_test_in_dispute(make):
    engine, agent = make(task("a"))
    one = engine.run.state.tasks[0]
    one.borrowed = ["test_base.py"]
    fixed = "def test_base():\n    assert 1\n"
    agent.then("tester", write(test_a=TEST_A, test_base=fixed))
    assert testing.write_tests(engine, one, "test_base.py is wrong") == ""
    write(test_base="")(engine.repo.work)
    assert testing.restore(engine, one) == (["test_base.py"], {"test_base.py"})
    assert (engine.repo.work / "test_base.py").read_text() == fixed


def test_a_project_test_that_an_earlier_task_removed_stays_removed(make):
    engine, _ = make(task("a"))
    engine.repo.remove(["test_base.py"])
    engine.repo.commit("gone")
    one = engine.run.state.tasks[0]
    assert testing.older_tests(engine, one) == set()
    assert testing.restore(engine, one) == ([], set())


def test_other_new_test_files_are_allowed(make):
    engine, _ = make(task("a"))
    write(test_extra=EMPTY)(engine.repo.work)
    assert testing.restore(engine, engine.run.state.tasks[0]) == ([], set())
    assert (engine.repo.work / "test_extra.py").exists()


@pytest.mark.parametrize("ignored", [False, True])
def test_a_planted_conftest_is_removed(make, ignored):
    engine, agent = make(task("a"))
    agent.then("tester", write(test_a=TEST_A))

    def cheat(work):
        write(a=BAD_A, conftest=CHEAT)(work)
        if ignored:
            (work / ".gitignore").write_text("conftest.py\n")

    agent.then("builder", cheat).then("builder", write(a=GOOD_A)).then("reviewer", nothing)
    engine.execute()
    assert "Your edits to conftest.py were undone" in agent.prompts[2][1]
    assert not (engine.repo.work / "conftest.py").exists()
    assert engine.run.state.tasks[0].attempts == 2


def test_a_conftest_that_the_plan_names_is_allowed(make):
    one = task("a")
    one.files.append("conftest.py")
    engine, _ = make(one)
    write(conftest="X = 1\n")(engine.repo.work)
    assert testing.restore(engine, engine.run.state.tasks[0]) == ([], set())
    assert (engine.repo.work / "conftest.py").exists()


def test_a_later_task_cannot_change_the_conftest_of_an_earlier_one(make):
    first, second = task("a"), task("b", "a")
    first.files.append("conftest.py")
    engine, _ = make(first, second)
    write(conftest="X = 1\n")(engine.repo.work)
    engine.repo.stage()
    engine.repo.commit("a")
    write(conftest=CHEAT)(engine.repo.work)
    restored, older = testing.restore(engine, engine.run.state.tasks[1])
    assert restored == ["conftest.py"] and older == {"conftest.py"}


def test_a_conftest_of_an_installed_package_is_left_alone(make, source):
    (source / ".gitignore").write_text(".venv/\n")
    commit(source)
    engine, _ = make(task("a"))
    package = engine.repo.work / ".venv" / "numpy"
    package.mkdir(parents=True)
    (package / "conftest.py").write_text("")
    assert testing.restore(engine, engine.run.state.tasks[0]) == ([], set())
    assert (package / "conftest.py").exists()
