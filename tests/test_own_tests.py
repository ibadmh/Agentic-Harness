"""Without a tester the builder writes its task's own tests, and code proves that they can fail."""

import json
import os

import pytest
from conftest import CONFIG, task, write

from agentic_harness.claude import Answer
from agentic_harness.config import ConfigError, parse
from agentic_harness.repo import git
from agentic_harness.sandbox import Output
from agentic_harness.state import DONE, NEEDS_HUMAN, Case

OWN = CONFIG + '[roles.tester]\nprovider = "none"\n'
TEST_A = "from a import f\n\n\ndef test_f():\n    assert f() == 1\n"
EMPTY = "def test_f():\n    assert True\n"
GOOD_A = "def f():\n    return 1\n"
BAD_A = "def f():\n    return 0\n"


def events(engine, kind):
    lines = (engine.run.dir / "events.jsonl").read_text().splitlines()
    return [e for e in map(json.loads, lines) if e["event"] == kind]


def nothing(_work):
    return None


def failure(prompt):
    return prompt.split("<previous_attempt_failed>")[1]


def test_only_the_tester_and_the_helpers_can_be_turned_off():
    assert parse(OWN).roles["tester"].provider == "none"
    with pytest.raises(ConfigError, match=r"roles\.tester"):
        parse('[roles.tester]\nprovider = "ollama"\n')
    with pytest.raises(ConfigError, match=r"roles\.builder"):
        parse('[roles.builder]\nprovider = "none"\n')


def test_one_session_writes_the_tests_and_the_code(make):
    engine, agent = make(task("a"), config=OWN)
    agent.then("builder", write(a=GOOD_A, test_a=TEST_A)).then("reviewer", nothing)
    engine.execute()
    one = engine.run.state.tasks[0]
    assert (one.status, one.attempts, one.note, one.tests_ready) == (DONE, 1, "", True)
    assert {"a.py", "test_a.py"} <= set(engine.repo.files())
    prompt = agent.prompts[0][1]
    assert "Write this task's tests" in prompt and "already written" not in prompt
    assert engine.repo._git("log", "--format=%s", "-2").splitlines() == ["a: Add a", "start"]


def test_the_tests_run_alone_on_the_code_from_before(make):
    """All of the new code is away, also what the task never listed, and then it is back."""
    config = OWN.replace("-m pytest -q -p no:cacheprovider {files}", "probe.py {files}")
    engine, agent = make(task("a"), config=config)
    seen, limits = [], []

    def check(script, log, *, work=None, minutes=None):
        limits.append(minutes)
        if "probe.py" in script:
            here = work or engine.repo.work
            seen.append(sorted(p.name for p in here.glob("*.py")))
            return type(engine.sandbox).check(engine.sandbox, "test -e a.py", log, work=work)
        return type(engine.sandbox).check(engine.sandbox, script, log, work=work)

    engine.sandbox.check = check
    agent.then("builder", write(a=GOOD_A, helper="x = 1\n", test_a=TEST_A))
    agent.then("reviewer", nothing)
    engine.execute()
    with_code = ["a.py", "helper.py", "test_a.py", "test_base.py"]
    assert limits[:3] == [None, None, None]  # the baseline, and both checks of the gate
    assert limits[3] == 1.0  # at least a minute
    assert seen[:2] == [with_code, ["test_a.py", "test_base.py"]]
    assert engine.run.state.tasks[0].status == DONE
    assert {"a.py", "helper.py", "test_a.py"} <= set(engine.repo.files())


def test_own_tests_that_prove_nothing_are_sent_back_with_the_work_in_place(make):
    engine, agent = make(task("a"), config=OWN)
    agent.then("builder", write(a=GOOD_A, test_a=EMPTY))

    def fix(work):
        assert (work / "a.py").read_text() == GOOD_A
        assert (work / "test_a.py").read_text() == EMPTY
        (work / "test_a.py").write_text(TEST_A)

    agent.then("builder", fix).then("reviewer", nothing)
    engine.execute()
    assert "passed before the code was written" in failure(agent.prompts[1][1])
    one = engine.run.state.tasks[0]
    assert (one.status, one.attempts, one.note) == (DONE, 2, "")
    assert (engine.repo.work / "test_a.py").read_text() == TEST_A
    assert not events(engine, "tests_never_failed")


def test_a_feature_that_already_exists_is_sent_back_once_and_recorded(make, source):
    (source / "a.py").write_text(GOOD_A)
    git("add", "-A", cwd=source)
    git("commit", "-q", "-m", "more", cwd=source)
    engine, agent = make(task("a"), config=OWN)
    agent.then("builder", write(test_a=TEST_A)).then("builder", nothing).then("reviewer", nothing)
    engine.execute()
    one = engine.run.state.tasks[0]
    assert (one.status, one.attempts) == (DONE, 2)
    assert "passed before the code was written" in one.note
    assert len(events(engine, "tests_never_failed")) == 1


@pytest.mark.parametrize("how", ["missing", "link", "ignored"])
def test_a_builder_without_usable_tests_does_not_pass(make, how):
    engine, agent = make(task("a"), config=OWN)

    def act(work):
        write(a=GOOD_A)(work)
        if how == "link":
            os.symlink("test_base.py", work / "test_a.py")
        elif how == "ignored":
            (work / "test_a.py").write_text(TEST_A)
            (work / ".gitignore").write_text("test_a.py\n")

    def repair(work):
        for name in ("test_a.py", ".gitignore"):
            (work / name).unlink(missing_ok=True)
        write(test_a=TEST_A)(work)

    agent.then("builder", act).then("builder", repair).then("reviewer", nothing)
    engine.execute()
    assert "test_a.py" in failure(agent.prompts[1][1])
    assert engine.run.state.tasks[0].status == DONE


def test_own_tests_must_name_every_case(make):
    one = task("a")
    one.cases = [Case("TC-01", "f", "call", "1", "normal", "unit"),
                 Case("TC-02", "f", "call", "1", "edge", "unit")]  # fmt: skip
    engine, agent = make(one, config=OWN)
    first = TEST_A.replace("test_f", "test_tc_01")
    agent.then("builder", write(a=GOOD_A, test_a=first))
    agent.then("builder", write(test_a=first + "\n\ndef test_tc_02():\n    assert f() == 1\n"))
    agent.then("reviewer", nothing)
    engine.execute()
    assert "TC-02" in failure(agent.prompts[1][1]) and "TC-01" not in failure(agent.prompts[1][1])
    assert engine.run.state.tasks[0].status == DONE


def test_a_retry_may_correct_its_own_tests(make):
    engine, agent = make(task("a"), config=OWN)
    wrong = TEST_A.replace("== 1", "== 9")
    agent.then("builder", write(a=GOOD_A, test_a=wrong))

    def fix(work):
        assert (work / "test_a.py").read_text() == wrong
        (work / "test_a.py").write_text(TEST_A)

    agent.then("builder", fix).then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE
    assert "were undone" not in agent.prompts[1][1]


def test_the_next_task_cannot_change_them(make):
    engine, agent = make(task("a"), task("b", "a"), config=OWN)
    agent.then("builder", write(a=GOOD_A, test_a=TEST_A))
    test_b = TEST_A.replace("from a", "from b")
    agent.then("builder", write(a=BAD_A, test_a=EMPTY, b=GOOD_A, test_b=test_b))
    agent.then("builder", write(a=GOOD_A)).then("reviewer", nothing)
    engine.execute()
    assert "test_a.py were undone" in failure(agent.prompts[2][1])
    assert (engine.repo.work / "test_a.py").read_text() == TEST_A
    assert engine.run.state.tasks[1].status == DONE


def test_a_task_given_up_leaves_nothing_behind(make):
    engine, agent = make(task("a"), config=OWN)
    for role in ["builder"] * (engine.cfg.retries + 1) + ["escalation"]:
        agent.then(role, write(a=BAD_A, test_a=TEST_A))
    engine.execute()
    assert engine.run.state.tasks[0].status == NEEDS_HUMAN
    assert sorted(engine.repo.files()) == ["AGENTS.md", "test_base.py"]


def test_an_older_test_in_dispute_goes_to_the_strongest_model(make, source):
    """The builder may not judge the older test itself, so a fresh session does."""
    (source / "test_base.py").write_text("import os\n\n\ndef test_base():\n"
                                         "    assert not os.path.exists('a.py')\n")  # fmt: skip
    git("commit", "-q", "-am", "strict", cwd=source)
    engine, agent = make(task("a"), config=OWN)

    def object_to(work):
        write(a=GOOD_A, test_a=TEST_A)(work)
        return {"test_problem": "test_base.py forbids a.py"}

    agent.then("builder", object_to).then("builder", object_to)

    def correct(work):
        assert not (work / "a.py").exists()
        assert (work / "test_a.py").read_text() == TEST_A
        (work / "test_base.py").write_text(EMPTY)

    agent.then("escalation", correct).then("reviewer", nothing)  # the kept work passes now
    engine.execute()
    assert "older tests are in dispute: test_base.py" in agent.prompts[2][1]
    assert engine.run.state.tasks[0].status == DONE
    assert (engine.repo.work / "test_base.py").read_text() == EMPTY
    assert (engine.repo.work / "a.py").read_text() == GOOD_A


def test_a_restart_brings_its_own_tests_back_too(make):
    engine, agent = make(task("a"), config=OWN)
    agent.then("builder", write(a=BAD_A, test_a=TEST_A))

    def stop(_work):
        raise KeyboardInterrupt

    agent.then("builder", stop)
    with pytest.raises(KeyboardInterrupt):
        engine.execute()
    engine.repo.discard()
    engine.run.requeue_interrupted()

    def fix(work):
        assert (work / "test_a.py").read_text() == TEST_A
        write(a=GOOD_A)(work)

    agent.then("builder", fix).then("reviewer", nothing)
    engine.execute()
    assert engine.run.state.tasks[0].status == DONE


def test_a_session_cut_off_before_its_tests_is_not_done(make):
    engine, agent = make(task("a"), config=OWN)

    def cut_off(work):
        write(a=GOOD_A)(work)
        return Answer(None, "out of turns")

    agent.then("builder", cut_off).then("builder", write(test_a=TEST_A)).then("reviewer", nothing)
    engine.execute()
    assert "out of turns" in failure(agent.prompts[1][1])
    assert engine.run.state.tasks[0].status == DONE


def test_waiting_for_what_does_not_exist_yet_counts_as_failing(make):
    """42 browser tests once waited 14 minutes for pages that only the new code had."""
    engine, agent = make(task("a"), config=OWN)
    local, limits = engine.sandbox.check, []

    def check(script, log, *, work=None, minutes=None):
        out = local(script, log, work=work)
        if minutes:
            limits.append(minutes)
            return Output(0, "", timed_out=True)  # stopped; the exit code says nothing then
        return out

    engine.sandbox.check = check
    clock = iter(range(0, 10**6, 90))  # every check seems to take 90 seconds
    engine.gate.clock = lambda: next(clock)
    agent.then("builder", write(a=GOOD_A, test_a=TEST_A)).then("reviewer", nothing)
    engine.execute()
    assert limits == [4.5]
    assert engine.run.state.tasks[0].status == DONE and not events(engine, "tests_never_failed")
